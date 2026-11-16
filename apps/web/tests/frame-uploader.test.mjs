import assert from "node:assert/strict";
import { test } from "node:test";
import { FrameUploader, readServerTimings, readVisionTiming, serverTimings } from "../src/capture/frame-uploader.ts";

const jpeg = () => new Blob([new Uint8Array([0xff, 0xd8, 0xff, 0xd9])], { type: "image/jpeg" });

function deferred() {
  let resolve;
  const promise = new Promise((yes) => { resolve = yes; });
  return { promise, resolve };
}

// 요청을 기록하고, 응답은 테스트가 직접 풀어 줄 수 있는 가짜 fetch입니다.
function harness(respond = () => new Response(JSON.stringify({ outcome: "UNKNOWN" }), { status: 200 })) {
  const calls = [];
  const logs = [];
  const fetchFake = (url, init) => {
    const gate = deferred();
    const call = { url, init, gate, aborted: false };
    init.signal.addEventListener("abort", () => { call.aborted = true; });
    calls.push(call);
    return new Promise((resolve, reject) => {
      init.signal.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
      gate.promise.then(() => resolve(respond(call)));
    });
  };
  const uploader = new FrameUploader({ fetch: fetchFake, log: (m) => logs.push(m) });
  return { uploader, calls, logs };
}

const tick = () => new Promise(setImmediate);

test("posts raw JPEG to the session frames endpoint with frame_seq", async () => {
  const { uploader, calls } = harness();
  uploader.setSession("abc/1");
  const pending = uploader.submit("abc/1", jpeg());
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, "/api/sessions/abc%2F1/frames?frame_seq=0");
  assert.equal(calls[0].init.method, "POST");
  assert.equal(calls[0].init.headers["Content-Type"], "image/jpeg");
  assert.ok(calls[0].init.body instanceof Blob);
  calls[0].gate.resolve();
  const result = await pending;
  assert.equal(result.status, "sent");
  assert.deepEqual(result.body, { outcome: "UNKNOWN" });
});

test("does not send without a session", async () => {
  const { uploader, calls } = harness();
  assert.equal(uploader.canSend, false);
  assert.deepEqual(await uploader.submit("x", jpeg()), { status: "skipped", reason: "no-session" });
  assert.equal(calls.length, 0);
});

test("frame_seq increases by one per session and resets for a new session", async () => {
  const { uploader, calls } = harness();
  uploader.setSession("s1");
  for (let i = 0; i < 3; i++) {
    const pending = uploader.submit("s1", jpeg());
    calls.at(-1).gate.resolve();
    await pending;
  }
  assert.deepEqual(calls.map((c) => c.url.split("=")[1]), ["0", "1", "2"]);
  uploader.setSession("s2");
  assert.equal(uploader.nextSeq, 0);
  const pending = uploader.submit("s2", jpeg());
  assert.match(calls.at(-1).url, /sessions\/s2\/frames\?frame_seq=0$/);
  calls.at(-1).gate.resolve();
  await pending;
});

test("setting the same session again keeps the sequence", async () => {
  const { uploader, calls } = harness();
  uploader.setSession("s1");
  const first = uploader.submit("s1", jpeg());
  calls[0].gate.resolve();
  await first;
  uploader.setSession("s1");
  assert.equal(uploader.nextSeq, 1);
});

test("a second frame is skipped while one is in flight", async () => {
  const { uploader, calls } = harness();
  uploader.setSession("s1");
  const first = uploader.submit("s1", jpeg());
  assert.equal(uploader.busy, true);
  assert.equal(uploader.canSend, false);
  assert.deepEqual(await uploader.submit("s1", jpeg()), { status: "skipped", reason: "busy" });
  assert.equal(calls.length, 1);
  calls[0].gate.resolve();
  await first;
  assert.equal(uploader.canSend, true);
  const next = uploader.submit("s1", jpeg());
  assert.match(calls[1].url, /frame_seq=1$/);
  calls[1].gate.resolve();
  await next;
});

test("ending the session aborts the in-flight request and discards its response", async () => {
  const { uploader, calls } = harness();
  uploader.setSession("s1");
  const pending = uploader.submit("s1", jpeg());
  uploader.setSession(null);
  assert.equal(calls[0].aborted, true);
  assert.equal((await pending).status, "discarded");
  assert.equal(uploader.busy, false);
  assert.equal(uploader.sessionId, null);
});

test("a late response from the previous session is discarded even if not aborted", async () => {
  // 취소 신호를 무시하고 응답이 도착하는 fetch를 흉내냅니다.
  let release;
  const gate = new Promise((resolve) => { release = resolve; });
  const uploader = new FrameUploader({ fetch: () => gate });
  uploader.setSession("old");
  const pending = uploader.submit("old", jpeg());
  uploader.setSession("new");
  release(new Response("{}", { status: 200 }));
  assert.equal((await pending).status, "discarded");
  // 새 세션의 순번과 busy 상태를 건드리지 않습니다.
  assert.equal(uploader.nextSeq, 0);
  assert.equal(uploader.busy, false);
});

test("old request finishing does not clear the busy flag of the new session's request", async () => {
  const { uploader, calls } = harness();
  uploader.setSession("old");
  const oldPending = uploader.submit("old", jpeg());
  uploader.setSession("new");
  const newPending = uploader.submit("new", jpeg());
  assert.equal((await oldPending).status, "discarded");
  assert.equal(uploader.busy, true);
  assert.match(calls[1].url, /sessions\/new\/frames\?frame_seq=0$/);
  calls[1].gate.resolve();
  assert.equal((await newPending).status, "sent");
});

test("a frame captured for another session is not sent", async () => {
  const { uploader, calls } = harness();
  uploader.setSession("new");
  assert.deepEqual(await uploader.submit("old", jpeg()), { status: "skipped", reason: "stale-session" });
  assert.equal(calls.length, 0);
});

test("error statuses are logged quietly and do not throw", async () => {
  for (const code of [404, 409, 413, 415, 422, 429, 501, 503]) {
    const { uploader, calls, logs } = harness(() => new Response("{}", { status: code }));
    uploader.setSession("s1");
    const pending = uploader.submit("s1", jpeg());
    calls[0].gate.resolve();
    const result = await pending;
    const { uploadMs, ...rest } = result;
    assert.deepEqual(rest, { status: "rejected", seq: 0, httpStatus: code });
    assert.ok(uploadMs >= 0);
    assert.match(logs.at(-1), new RegExp(String(code)));
    assert.equal(uploader.busy, false);
    // 거절된 순번은 소비된 것으로 보고 다음 요청은 다음 순번을 씁니다.
    assert.equal(uploader.nextSeq, 1);
  }
});

test("network failure is reported as failed and the uploader keeps working", async () => {
  let attempts = 0;
  const uploader = new FrameUploader({
    fetch: async () => {
      if (attempts++ === 0) throw new TypeError("Failed to fetch");
      return new Response("{}", { status: 200 });
    },
  });
  uploader.setSession("s1");
  assert.deepEqual(await uploader.submit("s1", jpeg()), { status: "failed", seq: 0, message: "Failed to fetch" });
  const retry = await uploader.submit("s1", jpeg());
  assert.equal(retry.status, "sent");
  assert.equal(retry.seq, 1);
});

test("a non-JSON success body still counts as sent", async () => {
  const { uploader, calls } = harness(() => new Response("ok", { status: 200 }));
  uploader.setSession("s1");
  const pending = uploader.submit("s1", jpeg());
  calls[0].gate.resolve();
  const result = await pending;
  assert.equal(result.status, "sent");
  assert.equal(result.body, null);
  await tick();
});

test("sent and rejected results carry upload time and Core's Vision round trip", async () => {
  const { uploader, calls } = harness(() => new Response("{}", {
    status: 200, headers: { "Server-Timing": 'core;dur=190.0;desc="Core handling", vision;dur=187.4;desc="Core-Vision gRPC round trip", '
      + "v_decode;dur=2.0, v_detect;dur=38.0, v_embed;dur=25.3, v_decide;dur=0.2, v_total;dur=66.0" },
  }));
  uploader.setSession("s1");
  const pending = uploader.submit("s1", jpeg());
  calls[0].gate.resolve();
  const result = await pending;
  assert.equal(result.visionMs, 187.4);
  assert.equal(result.coreMs, 190);
  assert.deepEqual(result.visionStages, { decode: 2, detect: 38, embed: 25.3, decide: 0.2, total: 66 });
  assert.ok(result.uploadMs >= 0);

  const timeout = harness(() => new Response("{}", { status: 504, headers: { "Server-Timing": "vision;dur=2001.0" } }));
  timeout.uploader.setSession("s1");
  const rejected = timeout.uploader.submit("s1", jpeg());
  timeout.calls[0].gate.resolve();
  assert.equal((await rejected).visionMs, 2001);
});

test("readVisionTiming ignores other metrics and malformed durations", () => {
  assert.equal(readVisionTiming(null), undefined);
  assert.equal(readVisionTiming("db;dur=5, vision;desc=x;dur=12.5"), 12.5);
  assert.equal(readVisionTiming("vision;dur=abc"), undefined);
  assert.equal(readVisionTiming("vision;dur=-1"), undefined);
  assert.equal(readVisionTiming("visionx;dur=3"), undefined);
});

test("readServerTimings keeps every well-formed metric once; serverTimings maps the known ones", () => {
  const header = 'core;dur=75.2;desc="Core handling", vision;dur=70.0, vision;dur=1, v_detect;dur=38, v_total;dur=x, db;desc=no-dur';
  assert.deepEqual([...readServerTimings(header)], [["core", 75.2], ["vision", 70], ["v_detect", 38]]);
  assert.deepEqual(serverTimings(header), { coreMs: 75.2, visionMs: 70, visionStages: { detect: 38 } });
  assert.deepEqual(serverTimings(null), {});
  assert.deepEqual(serverTimings("vision;dur=5"), { visionMs: 5 });
});
