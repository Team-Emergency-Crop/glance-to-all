import assert from "node:assert/strict";
import { test } from "node:test";
import {
  clearFrameTimings, endToEndMs, frameTimingCsv, frameTimingKey, frameTimingRecord, loadFrameTimings,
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

test("a recognized frame keeps outcome, artwork and the measured durations", () => {
  const record = frameTimingRecord(capture(), sent(), "/visit-lab.html", now);
  assert.deepEqual(record, {
    savedAt: "2026-11-07T00:00:00.000Z", page: "/visit-lab.html", sessionId: "s1", frameSeq: 3, trigger: "still",
    status: "sent", httpStatus: 200, outcome: "RECOGNIZED", artworkId: "759_29429", jpegBytes: 81234,
    selectMs: 412.3, encodeMs: 18.6, uploadMs: 540.25, visionMs: 201.4,
  });
  assert.equal(endToEndMs(record), undefined);
});

test("an aim-triggered frame keeps the attention state, Core time and Vision stages", () => {
  const record = frameTimingRecord(
    capture({ trigger: "aim", state: "AIMING", aimDeg: 1.234, walkStd: 0.4321, considered: 12, aimHoldMs: 712, selectMs: 1000, frameAgeMs: 380 }),
    sent({ coreMs: 75.2, visionStages: { decode: 2, detect: 38, embed: 25.3, decide: 0.2, total: 66 } }), "/", now);
  assert.equal(record.state, "AIMING");
  assert.deepEqual([record.aimDeg, record.walkStd, record.considered, record.aimHoldMs, record.frameAgeMs, record.coreMs],
    [1.234, 0.4321, 12, 712, 380, 75.2]);
  assert.deepEqual([record.visionDecodeMs, record.visionDetectMs, record.visionEmbedMs, record.visionDecideMs, record.visionTotalMs],
    [2, 38, 25.3, 0.2, 66]);
  assert.equal(endToEndMs(record), 380 + 18.6 + 540.25);
  // 센서가 없을 때(NaN 각도)는 빈칸으로 둡니다.
  const noSensor = frameTimingRecord(capture({ trigger: "aim", aimDeg: Number.NaN }), sent(), "/", now);
  assert.equal("aimDeg" in noSensor, false);
  assert.equal("state" in noSensor, false);
});

test("rejected, failed and skipped results", () => {
  const rejected = frameTimingRecord(capture({ trigger: "manual", selectMs: undefined }),
    { status: "rejected", seq: 4, httpStatus: 504, uploadMs: 2100, coreMs: 2102, visionMs: 2001 }, "/visit-lab.html", now);
  assert.equal(rejected.httpStatus, 504);
  assert.equal(rejected.outcome, null);
  assert.equal(rejected.coreMs, 2102);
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
  const badState = storage([[frameTimingKey(later), JSON.stringify({ ...later, state: "RUNNING" })]]);
  assert.throws(() => loadFrameTimings(badState), /형식/);
});

test("CSV has a stable header, rounds durations and leaves unmeasured cells empty", () => {
  const record = frameTimingRecord(capture({ trigger: "manual", selectMs: undefined }), sent({ visionMs: undefined }), "/", now);
  const [header, row] = frameTimingCsv([record]).replace("﻿", "").trim().split("\r\n");
  assert.equal(header, '"saved_at","page","session_id","frame_seq","trigger","status","http_status","outcome","artwork_id",'
    + '"jpeg_bytes","state","aim_deg","walk_std","considered","score","resumed","aim_hold_ms","select_ms","frame_age_ms","encode_ms","upload_ms",'
    + '"core_ms","core_vision_ms","vision_decode_ms","vision_detect_ms","vision_embed_ms","vision_decide_ms","vision_total_ms","e2e_ms"');
  assert.equal(row, '"2026-11-07T00:00:00.000Z","/","s1","3","manual","sent","200","RECOGNIZED","759_29429","81234",'
    + '"","","","","","","","","","18.6","540.3","","","","","","","",""');

  const aim = frameTimingRecord(
    capture({ trigger: "aim", state: "AIMING", aimDeg: 1.2345, walkStd: 0.43215, considered: 12, score: 2783.46, resumed: true,
      aimHoldMs: 712.44, frameAgeMs: 380 }),
    sent({ coreMs: 75.25, visionStages: { detect: 38.04, total: 66 } }), "/", now);
  const aimRow = frameTimingCsv([aim]).replace("﻿", "").trim().split("\r\n")[1];
  assert.equal(aimRow, '"2026-11-07T00:00:00.000Z","/","s1","3","aim","sent","200","RECOGNIZED","759_29429","81234",'
    + '"AIMING","1.23","0.432","12","2783.5","1","712.4","412.3","380","18.6","540.3","75.3","201.4","","38","","","66","938.9"');
});
