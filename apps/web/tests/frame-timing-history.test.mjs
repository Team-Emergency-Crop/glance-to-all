import assert from "node:assert/strict";
import { test } from "node:test";
import {
  clearFrameTimings, frameTimingCsv, frameTimingKey, frameTimingRecord, loadFrameTimings,
} from "../src/capture/frame-timing-history.ts";

const now = new Date("2026-11-07T00:00:00.000Z");
const capture = (changes) => ({ sessionId: "s1", trigger: "still", jpegBytes: 81234, selectMs: 412.3, encodeMs: 18.6, ...changes });
const sent = (changes) => ({
  status: "sent", seq: 3, uploadMs: 540.25, visionMs: 201.4,
  body: { outcome: "RECOGNITION_OUTCOME_RECOGNIZED", selected_artwork: { artwork_id: "759_29429" } }, ...changes,
});

function storage(entries = []) {
  const values = new Map(entries);
  return {
    get length() { return values.size; }, key: (index) => [...values.keys()][index] ?? null,
    getItem: (key) => values.get(key) ?? null, setItem: (key, value) => values.set(key, value),
    removeItem: (key) => values.delete(key),
  };
}

test("a recognized frame keeps outcome, artwork and all four durations", () => {
  const record = frameTimingRecord(capture(), sent(), "/visit-lab.html", now);
  assert.deepEqual(record, {
    savedAt: "2026-11-07T00:00:00.000Z", page: "/visit-lab.html", sessionId: "s1", frameSeq: 3, trigger: "still",
    status: "sent", httpStatus: 200, outcome: "RECOGNIZED", artworkId: "759_29429", jpegBytes: 81234,
    selectMs: 412.3, encodeMs: 18.6, uploadMs: 540.25, visionMs: 201.4,
  });
});

test("rejected, failed and skipped results", () => {
  const rejected = frameTimingRecord(capture({ trigger: "manual", selectMs: undefined }),
    { status: "rejected", seq: 4, httpStatus: 504, uploadMs: 2100, visionMs: 2001 }, "/visit-lab.html", now);
  assert.equal(rejected.httpStatus, 504);
  assert.equal(rejected.outcome, null);
  assert.equal("selectMs" in rejected, false);
  const failed = frameTimingRecord(capture(), { status: "failed", seq: 5, message: "Failed to fetch" }, "/", now);
  assert.equal(failed.httpStatus, null);
  assert.equal("uploadMs" in failed, false);
  assert.equal(frameTimingRecord(capture(), { status: "skipped", reason: "busy" }, "/", now), null);
});

test("history restores in time order, rejects tampered rows and clears only its own keys", () => {
  const later = frameTimingRecord(capture(), sent({ seq: 1 }), "/", new Date("2026-11-07T00:00:02Z"));
  const earlier = frameTimingRecord(capture(), sent({ seq: 0 }), "/", new Date("2026-11-07T00:00:01Z"));
  const store = storage([[frameTimingKey(later), JSON.stringify(later)], [frameTimingKey(earlier), JSON.stringify(earlier)],
    ["glance.turn-timing.v1:x", "{}"]]);
  assert.deepEqual(loadFrameTimings(store).map((record) => record.frameSeq), [0, 1]);
  clearFrameTimings(store);
  assert.equal(store.length, 1);

  const bad = storage([[frameTimingKey(later), JSON.stringify({ ...later, visionMs: -1 })]]);
  assert.throws(() => loadFrameTimings(bad), /형식/);
});

test("CSV has a stable header, rounds durations and leaves unmeasured cells empty", () => {
  const record = frameTimingRecord(capture({ trigger: "manual", selectMs: undefined }), sent({ visionMs: undefined }), "/", now);
  const [header, row] = frameTimingCsv([record]).replace("﻿", "").trim().split("\r\n");
  assert.equal(header, '"saved_at","page","session_id","frame_seq","trigger","status","http_status","outcome","artwork_id",'
    + '"jpeg_bytes","select_ms","encode_ms","upload_ms","core_vision_ms"');
  assert.equal(row, '"2026-11-07T00:00:00.000Z","/","s1","3","manual","sent","200","RECOGNIZED","759_29429","81234","","18.6","540.3",""');
});
