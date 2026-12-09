import assert from "node:assert/strict";
import { test } from "node:test";
import { createTurnMetrics } from "../turn-metrics.js";

test("joins input, Core and output by IDs without mixing clocks or logging text", () => {
  let clock = 0;
  const emitted = [];
  const m = createTurnMetrics({ now: () => clock, onRecord: r => emitted.push(r) });
  const emit = (at, type, extra = {}) => { clock = at; m.observe({ type, sessionId: "s", utteranceId: "u", turnId: "t", ...extra }); };
  emit(0, "input_start"); emit(10, "recognition_ready");
  emit(20, "turn_start", { trigger: "user_speech", artworkId: "a" });
  emit(100, "input_stop"); emit(130, "recognition_end");
  emit(140, "input_submitted", { text: "비공개 질문" });
  emit(200, "audio_received", { index: 0, server: { server_first_audio_ms: 50, token: "secret", stt_ms: NaN } });
  emit(210, "audio_scheduled", { leadMs: 30 });
  emit(300, "turn_end", { server: { tts_ms: 80, server_elapsed_ms: 150 } });
  emit(400, "output_completed", { receivedCount: 1, underrunCount: 0 });
  const r = m.records()[0];
  assert.equal(r.client.stop_to_submit_ms, 40);
  assert.equal(r.client.submit_to_first_audio_ms, 60);
  assert.equal(r.client.submit_to_first_schedule_ms, 100);
  assert.equal(r.server.server_first_audio_ms, 50);
  assert.equal(r.server.tts_ms, 80);
  assert.equal(r.server.stt_ms, undefined);
  assert.equal(emitted.length, 1);
  assert.ok(!m.jsonl().includes("비공개")); assert.ok(!m.jsonl().includes("secret"));
});

test("records discarded inputs, disconnects and zero-audio turns as separate attempts", () => {
  const m = createTurnMetrics({ now: () => 0 });
  m.observe({ type: "input_start", sessionId: "s", utteranceId: "u" });
  m.observe({ type: "input_discarded", sessionId: "s", utteranceId: "u", reason: "input_timeout" });
  m.observe({ type: "turn_start", sessionId: "s", turnId: "a", trigger: "auto_commentary" });
  m.observe({ type: "session_disconnected", sessionId: "s" });
  m.observe({ type: "turn_start", sessionId: "new", turnId: "b", trigger: "auto_commentary" });
  m.observe({ type: "output_completed", sessionId: "new", turnId: "b", receivedCount: 0 });
  assert.deepEqual(m.records().map(r => r.status), ["timed_out", "disconnected", "completed"]);
});

test("bounded history reports evictions and opt-in transcripts", () => {
  const m = createTurnMetrics({ limit: 1, includeTranscript: true, now: () => 0 });
  for (const u of ["u1", "u2"]) {
    m.observe({ type: "input_start", sessionId: "s", utteranceId: u });
    m.observe({ type: "input_submitted", sessionId: "s", utteranceId: u, text: "질문" });
    m.observe({ type: "input_discarded", sessionId: "s", utteranceId: u, reason: "cancelled" });
  }
  assert.equal(m.records()[0].transcript, "질문");
  assert.equal(m.evictedCount(), 1);
});

test("perceived commentary start runs from the recognizing aim to the first scheduled sound, in either event order", () => {
  let clock = 0;
  const m = createTurnMetrics({ now: () => clock });
  const at = (time, event) => { clock = time; m.observe({ sessionId: "s", ...event }); };
  // Frame response first: the aim began 900 ms before the recognized result reached the page.
  at(1000, { type: "aim_recognized", sinceAimMs: 900, artworkId: "a" });
  at(1050, { type: "turn_start", turnId: "t1", trigger: "auto_commentary", artworkId: "a" });
  at(1500, { type: "audio_received", turnId: "t1", index: 0 });
  at(1600, { type: "audio_scheduled", turnId: "t1", leadMs: 200 });
  at(9000, { type: "output_completed", turnId: "t1", receivedCount: 1 });
  // turn_start first: Core announced the commentary before this frame's response arrived.
  at(20000, { type: "turn_start", turnId: "t2", trigger: "auto_commentary", artworkId: "b" });
  at(20100, { type: "aim_recognized", sinceAimMs: 600, artworkId: "b" });
  at(20900, { type: "audio_scheduled", turnId: "t2", leadMs: 0 });
  at(25000, { type: "output_completed", turnId: "t2", receivedCount: 1 });
  // A question turn, another artwork's aim, or a stale aim never gets the value.
  at(26000, { type: "aim_recognized", sinceAimMs: 100, artworkId: "c" });
  at(26100, { type: "turn_start", turnId: "t3", trigger: "auto_commentary", artworkId: "d" });
  at(26200, { type: "audio_scheduled", turnId: "t3", leadMs: 0 });
  at(26300, { type: "output_completed", turnId: "t3", receivedCount: 1 });
  at(90000, { type: "turn_start", turnId: "t4", trigger: "auto_commentary", artworkId: "c" });
  at(90100, { type: "audio_scheduled", turnId: "t4", leadMs: 0 });
  at(90200, { type: "output_completed", turnId: "t4", receivedCount: 1 });
  at(90300, { type: "aim_recognized", sinceAimMs: -5 });
  assert.deepEqual(m.records().map(r => r.client.aim_to_first_schedule_ms), [1700, 1400, undefined, undefined]);
});
