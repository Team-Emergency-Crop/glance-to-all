import assert from "node:assert/strict";
import { test } from "node:test";
import { clearTimingHistory, loadTimingHistory, timingHistoryCsv, timingRecordKey } from "../src/playback/timing-history.ts";

const record = changes => ({
  sessionId: "s1", turnId: "t1", artworkId: "A001", trigger: "auto_commentary", status: "completed",
  server: { rag_first_text_ms: 250, tts_first_ms: 400 }, firstPlaybackMs: 850,
  savedAt: "2026-11-06T00:00:00.000Z", page: "/visit-lab.html", ...changes,
});

function storage(entries = []) {
  const values = new Map(entries);
  return {
    get length() { return values.size; }, key: index => [...values.keys()][index] ?? null,
    getItem: key => values.get(key) ?? null, setItem: (key, value) => values.set(key, value),
    removeItem: key => values.delete(key),
  };
}

test("history restores terminal records chronologically and keeps session identities separate", () => {
  const older = record();
  const newer = record({ sessionId: "s2", status: "cancelled", savedAt: "2026-11-06T00:01:00.000Z" });
  const store = storage([
    [timingRecordKey(newer), JSON.stringify(newer)], ["other-feature", "unrelated"],
    [timingRecordKey(older), JSON.stringify(older)],
  ]);
  assert.deepEqual(loadTimingHistory(store), [older, newer]);
  clearTimingHistory(store);
  assert.equal(store.length, 1);
  assert.equal(store.getItem("other-feature"), "unrelated");
});

test("invalid saved data is rejected without deleting or rewriting it", () => {
  for (const data of ["{", JSON.stringify(record({ status: "running" })),
    JSON.stringify(record({ server: { stt_ms: -1 } })), JSON.stringify(record({ firstAudioMs: "2" })),
    JSON.stringify(record({ maxGapMs: -1 })), JSON.stringify(record({ wavCount: "3" })),
    JSON.stringify(record({ turnId: "another-turn" })), JSON.stringify(record({ savedAt: "invalid" }))]) {
    const key = timingRecordKey(record());
    const store = storage([[key, data]]);
    assert.throws(() => loadTimingHistory(store));
    assert.equal(store.getItem(key), data);
  }
});

test("CSV contains all timing columns in ms, preserves zero and leaves absent values blank", () => {
  const csv = timingHistoryCsv([record({ artworkId: null, status: "error", server: { stt_ms: 0 }, wavCount: 3, maxGapMs: 0 })]);
  assert.ok(csv.startsWith("\uFEFF"));
  const [header, line] = csv.slice(1).trimEnd().split("\r\n").map(line => line.split(",").map(cell => cell.slice(1, -1)));
  const row = Object.fromEntries(header.map((key, i) => [key, line[i]]));
  assert.equal(header.length, 20);
  assert.equal(row.wav_count, "3");
  assert.equal(row.max_gap_ms, "0");
  assert.equal(row.receive_to_play_ms, "");
  assert.equal(row.tts_first_chunk_ms, "");
  assert.equal(row.stt_ms, "0");
  assert.equal(row.first_playback_ms, "850");
  assert.equal(row.artwork_id, "");
  assert.equal(row.tts_ms, "");
  assert.equal(row.status, "error");
});

test("CSV quotes delimiters and line breaks and neutralizes spreadsheet formulas", () => {
  const csv = timingHistoryCsv([record({ turnId: '=HYPERLINK("bad")', artworkId: '작품,"A"\n1' })]);
  assert.ok(csv.includes('"\'=HYPERLINK(""bad"")"'));
  assert.ok(csv.includes('"작품,""A""\n1"'));
});
