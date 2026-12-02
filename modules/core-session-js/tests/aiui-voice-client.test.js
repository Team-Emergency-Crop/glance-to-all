import assert from "node:assert/strict";
import { test } from "node:test";
import { createAiuiVoiceClient } from "../aiui-voice-client.js";
import { fakeContext, frame } from "../../audio-output-js/tests/fixtures.js";

test("real input/session/output modules produce a correlated completed metric and preserve barge-in", async () => {
  const sent = [], records = [], engines = [], ctx = fakeContext();
  let clock = 0;
  const socket = { readyState: 1, send: wire => sent.push(JSON.parse(wire)), close() {} };
  const c = createAiuiVoiceClient({ url: "ws://test/ws/session", now: () => clock,
    onRecord: r => records.push(r), createUtteranceId: () => `u${engines.length + 1}`,
    createContext: () => ctx, createSocket: () => socket,
    createRecognition: () => {
      const r = { addEventListener(type, listener) { this[`on${type}`] = listener; },
        start() { this.onstart(); }, stop() {}, abort() { this.onend(); } };
      engines.push(r); return r;
    },
  });
  const event = (seq, type, payload) => socket.onmessage({ data: JSON.stringify({ session_id: "s1", seq, type, payload }) });
  c.connect(); socket.onmessage({ data: JSON.stringify({ type: "session.created", session_id: "s1", capabilities: { text_input: true } }) });
  await c.tap();
  event(0, "turn_start", { turn_id: "t1", client_utterance_id: "u1", trigger: "user_speech" });
  clock = 100; c.tap();
  const segment = [{ transcript: "질문" }]; segment.isFinal = true;
  engines[0].onresult({ results: [segment] }); clock = 150; engines[0].onend();
  assert.deepEqual(sent.map(e => e.type), ["speech_start", "question_text"]);
  clock = 200; socket.onmessage({ data: frame(0, { timings: { tts_first_chunk_ms: 12 } }) });
  event(1, "turn_end", { turn_id: "t1", total_chunks: 1, timings: { server_elapsed_ms: 40 } });
  clock = 300; ctx.sources[0].end();
  assert.equal(sent.at(-1).type, "playback_end");
  assert.equal(records[0].status, "completed");
  assert.equal(records[0].client.submit_to_first_audio_ms, 50);
  assert.equal(records[0].server.tts_first_chunk_ms, 12);
  assert.ok(!c.exportMetrics().includes("질문"));
  await c.tap();
  assert.equal(sent.at(-1).type, "speech_start");
  await c.dispose();
});

for (const finished of [false, true]) {
  test(`user stop finalizes one cancelled metric ${finished ? "after" : "before"} turn_end`, async () => {
    const sent = [], records = [], ctx = fakeContext();
    const socket = { readyState: 1, send: wire => sent.push(JSON.parse(wire)), close() {} };
    const c = createAiuiVoiceClient({ url: "ws://test/ws/session", onRecord: r => records.push(r),
      createContext: () => ctx, createSocket: () => socket,
    });
    const event = (seq, type, payload) => socket.onmessage({ data: JSON.stringify({ session_id: "s1", seq, type, payload }) });
    try {
      c.connect();
      socket.onmessage({ data: JSON.stringify({ type: "session.created", session_id: "s1", capabilities: { text_input: true } }) });
      event(0, "turn_start", { turn_id: "t1", trigger: "auto_commentary", artwork_id: "a1" });
      socket.onmessage({ data: frame(0) });
      if (finished) event(1, "turn_end", { turn_id: "t1", total_chunks: 1 });
      const lateEnded = ctx.sources[0].onended;
      assert.equal(c.stop(), true);
      assert.equal(c.output.snapshot().state, "cancelled");
      assert.equal(c.metrics.records()[0].status, "cancelled");
      assert.equal(records.length, 1);
      assert.equal(records[0].reason, "user_stop");
      assert.equal(records[0].received_count, 1);
      assert.equal(records[0].underrun_count, 0);
      assert.equal(JSON.parse(c.exportMetrics().trim()).status, "cancelled");
      assert.equal(c.stop(), false);
      lateEnded();
      if (!finished) event(1, "turn_end", { turn_id: "t1", total_chunks: 1 });
      c.disconnect();
      assert.equal(records.length, 1);
      assert.equal(c.metrics.records()[0].status, "cancelled");
      assert.deepEqual(sent, [{ type: "playback_abort", turn_id: "t1", outcome: "stopped", reason: "user_stop" }]);
    } finally { await c.dispose(); }
  });
}

test("a finished record is sent to Core as client_metrics only when Core advertises it", async () => {
  const sent = [], ctx = fakeContext();
  let clock = 0;
  const socket = { readyState: 1, send: wire => sent.push(JSON.parse(wire)), close() {} };
  const engines = [];
  const c = createAiuiVoiceClient({ url: "ws://test/ws/session", now: () => clock, includeTranscript: true,
    createUtteranceId: () => "u1", createContext: () => ctx, createSocket: () => socket,
    createRecognition: () => {
      const r = { addEventListener(type, listener) { this[`on${type}`] = listener; },
        start() { this.onstart(); }, stop() {}, abort() { this.onend(); } };
      engines.push(r); return r;
    },
  });
  const event = (seq, type, payload) => socket.onmessage({ data: JSON.stringify({ session_id: "s1", seq, type, payload }) });
  c.connect();
  socket.onmessage({ data: JSON.stringify({ type: "session.created", session_id: "s1",
    capabilities: { text_input: true, client_metrics: true } }) });
  await c.tap();
  event(0, "turn_start", { turn_id: "t1", client_utterance_id: "u1", trigger: "user_speech" });
  clock = 100; c.tap();
  const segment = [{ transcript: "비공개 질문" }]; segment.isFinal = true;
  engines[0].onresult({ results: [segment] }); clock = 150; engines[0].onend();
  clock = 200; socket.onmessage({ data: frame(0) });
  event(1, "turn_end", { turn_id: "t1", total_chunks: 1 });
  clock = 300; ctx.sources[0].end();
  const metrics = sent.filter(e => e.type === "client_metrics");
  assert.equal(metrics.length, 1);
  assert.equal(metrics[0].turn_id, "t1");
  assert.equal(metrics[0].client_utterance_id, "u1");
  assert.equal(metrics[0].status, "completed");
  assert.equal(metrics[0].input_mode, "aiui_stt");
  assert.equal(metrics[0].timings.stop_to_submit_ms, 50);
  assert.equal(metrics[0].timings.submit_to_first_audio_ms, 50);
  assert.ok(!JSON.stringify(metrics[0]).includes("비공개 질문"));
  assert.ok(new TextEncoder().encode(JSON.stringify(metrics[0])).length <= 4096);
  await c.dispose();
});
