import assert from "node:assert/strict";
import { test } from "node:test";
import { summarizeTurns, turnsCsv, validateTurn } from "../turn-metrics.mjs";

function row(id, status = "completed", latency = 10) {
  return { schema: "glance.audio-turn.v1", session_id: "s", client_utterance_id: id, turn_id: id,
    input_mode: "aiui_stt", trigger: "user_speech", status, client: { submit_to_first_schedule_ms: latency },
    server: {}, received_count: status === "completed" ? 1 : 0, underrun_count: 0 };
}

test("latency percentiles include successful audio only; denominator retains failures and zero audio", () => {
  const empty = row("silent"); empty.received_count = 0;
  const records = [row("1", "completed", 10), row("2", "completed", 50), row("3", "error"), empty];
  const g = summarizeTurns(records).groups[0];
  assert.equal(g.attempts, 4); assert.equal(g.audio_successes, 2);
  assert.equal(g.audio_success_rate, 0.5);
  assert.deepEqual(g.latency.submit_to_first_schedule_ms, { n: 2, p50: 10, p95: 50 });
  assert.equal(summarizeTurns([...records, records[0]]).duplicates, 1);
});

test("opt-in transcripts can be evaluated against references without emitting text in CSV", () => {
  const r = { ...row("1"), transcript: "그 작품" };
  const g = summarizeTurns([r], [{ session_id: "s", client_utterance_id: "1", text: "이 작품" }]).groups[0];
  assert.equal(g.accuracy.samples, 1);
  assert.equal(g.accuracy.cer, 1 / 3); assert.equal(g.accuracy.wer, 0.5);
  assert.ok(!turnsCsv([r]).includes("그 작품"));
  assert.equal(summarizeTurns([row("1")]).groups[0].accuracy.cer, null);
});

test("malformed and pending records are rejected, CSV cells cannot become formulas", () => {
  assert.throws(() => validateTurn({ ...row("1"), client: { latency: -1 } }));
  assert.throws(() => validateTurn(row("1", "pending")));
  assert.throws(() => validateTurn({ ...row("1"), marks: { started: "private text" } }));
  assert.throws(() => validateTurn({ ...row("1"), history_evicted_before: -1 }));
  assert.throws(() => validateTurn({ ...row("1"), client_clock: "another clock" }));
  assert.throws(() => validateTurn({ ...row("1"), client: { unknown_field: 1 } }));
  assert.match(turnsCsv([{ ...row("1"), session_id: "=1+1" }]), /'=1\+1/);
});
