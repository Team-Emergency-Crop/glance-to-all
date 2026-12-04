import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { createAttentionFrameLoop, parseRecognition, recognitionFetch } from "../attention-frame-loop.js";

const loops = [];
afterEach(() => { while (loops.length) loops.pop().stop(); });
const settle = async (n = 40) => { for (let i = 0; i < n; i++) await new Promise(resolve => setImmediate(resolve)); };

function fixture({ outcomes = [], session = "s1", captureError = null } = {}) {
  const fx = { clock: 0, captures: 0, closes: 0, sent: [], results: [], errors: [], session };
  const gate = { state: "SCANNING", next: "SCANNING", push() { this.state = this.next; return { state: this.state }; } };
  const recognitions = new Map();
  fx.uploader = {
    snapshot: () => ({ sessionId: fx.session }),
    async submit(sessionId, jpeg) {
      const seq = fx.sent.length;
      fx.sent.push({ sessionId, jpeg, at: fx.clock });
      const [outcome, artworkId = null] = outcomes.shift() ?? ["UNKNOWN"];
      recognitions.set(seq, { outcome, artworkId, title: artworkId });
      return { status: "sent", seq };
    },
  };
  fx.loop = createAttentionFrameLoop({
    uploader: fx.uploader, gate,
    captureJpeg: async () => { fx.captures++; if (captureError) throw captureError; return new ArrayBuffer(3); },
    closeCamera: () => { fx.closes++; },
    takeRecognition: seq => recognitions.get(seq) ?? null,
    now: () => fx.clock,
    sleep: async ms => { fx.clock += ms; await new Promise(resolve => setImmediate(resolve)); },
    onResult: r => fx.results.push(r), onError: e => fx.errors.push(e),
  });
  loops.push(fx.loop);
  fx.aim = state => { gate.next = state; fx.loop.pushMotion(fx.clock, null, { x: 0, y: 0, z: 0 }); };
  return fx;
}

test("no capture until the wearer aims; aiming sends a burst under the Core session", async () => {
  const fx = fixture({ outcomes: [["UNCERTAIN"], ["RECOGNIZED", "a"], ["RECOGNIZED", "a"]] });
  fx.loop.start();
  await settle();
  assert.equal(fx.captures, 0);
  fx.aim("AIMING");
  await settle(80);
  assert.ok(fx.sent.length >= 3);
  assert.ok(fx.sent.every(s => s.sessionId === "s1"));
  assert.equal(fx.results[1].recognition.artworkId, "a");
  // burst gap 200 ms; the same artwork twice in a row switches to the 3 s confirmed interval
  assert.equal(fx.sent[1].at - fx.sent[0].at, 200);
  assert.equal(fx.sent[3].at - fx.sent[2].at, 3000);
});

test("without a confirmed artwork the follow interval is 1 s, then 3 s", async () => {
  const fx = fixture();
  fx.loop.start();
  fx.aim("AIMING");
  await settle(120);
  const gaps = fx.sent.slice(1, 5).map((s, i) => s.at - fx.sent[i].at);
  assert.deepEqual(gaps, [200, 200, 1000, 3000]);
});

test("looking away stops capturing; the camera is left to captureJpeg's idle close", async () => {
  const fx = fixture();
  fx.loop.start();
  fx.aim("AIMING");
  await settle(20);
  const sent = fx.sent.length;
  fx.aim("SCANNING");
  await settle(40);
  assert.ok(fx.sent.length <= sent + 1);
  assert.equal(fx.closes, 0);
  assert.equal(fx.loop.snapshot().capturing, false);
});

test("two NO_ARTWORK close the camera and wait for the next aim", async () => {
  const fx = fixture({ outcomes: [["NO_ARTWORK"], ["NO_ARTWORK"]] });
  fx.loop.start();
  fx.aim("AIMING");
  await settle(80);
  assert.equal(fx.sent.length, 2);
  assert.equal(fx.closes, 1);
  assert.equal(fx.loop.state, "stopped");
  fx.aim("AIMING"); // still the same aim
  await settle(20);
  assert.equal(fx.sent.length, 2);
  fx.aim("SCANNING");
  fx.aim("AIMING");
  await settle(20);
  assert.ok(fx.sent.length > 2);
});

test("no session or a stopped page never captures; stop closes the camera", async () => {
  const fx = fixture({ session: null });
  fx.loop.start();
  fx.aim("AIMING");
  await settle(20);
  assert.equal(fx.captures, 0);
  fx.session = "s2";
  fx.aim("AIMING"); // the next sensor sample starts the waiting aim
  await settle(20);
  assert.ok(fx.captures > 0);
  fx.loop.stop();
  assert.equal(fx.closes, 1);
  const n = fx.captures;
  fx.aim("SCANNING"); fx.aim("AIMING");
  await settle(20);
  assert.equal(fx.captures, n);
});

test("capture errors close the camera and retry on the next aim", async () => {
  const fx = fixture({ captureError: new Error("Camera open timed out") });
  fx.loop.start();
  fx.aim("AIMING");
  await settle(20);
  assert.equal(fx.captures, 1);
  assert.deepEqual(fx.errors, ["capture-failed"]);
  assert.equal(fx.closes, 1);
  fx.aim("AIMING");
  await settle(20);
  assert.equal(fx.captures, 1);
  fx.aim("SCANNING"); fx.aim("AIMING");
  await settle(20);
  assert.equal(fx.captures, 2);
});

test("recognitionFetch reads the frame result and passes the response through", async () => {
  const body = { outcome: "RECOGNITION_OUTCOME_RECOGNIZED", selected_artwork: { artwork_id: "756_27555", title: "아테나" } };
  const rf = recognitionFetch(async () => ({ ok: true, status: 200, json: async () => body }));
  const response = await rf.fetch("https://core/api/sessions/s/frames?frame_seq=7", {});
  assert.equal(response.ok, true);
  assert.deepEqual(rf.take(7), { outcome: "RECOGNIZED", artworkId: "756_27555", title: "아테나" });
  assert.equal(rf.take(7), null);
  const bad = recognitionFetch(async () => ({ ok: false, status: 504, json: async () => ({}) }));
  assert.equal((await bad.fetch("x?frame_seq=1")).status, 504);
  assert.equal(bad.take(1), null);
});

test("parseRecognition names an artwork only for RECOGNIZED", () => {
  assert.deepEqual(parseRecognition({ outcome: "RECOGNITION_OUTCOME_UNCERTAIN", selected_artwork: { artwork_id: "x" } }),
    { outcome: "UNCERTAIN", artworkId: null, title: null });
  assert.equal(parseRecognition({ outcome: "RECOGNITION_OUTCOME_RECOGNIZED" }).outcome, "ERROR");
  assert.equal(parseRecognition(null).outcome, "ERROR");
});
