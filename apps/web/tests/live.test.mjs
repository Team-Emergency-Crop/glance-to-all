import assert from "node:assert/strict";
import { test } from "node:test";
import { LiveAudio } from "../src/live-audio.ts";
import { barPercent, boxPercent, frameLabel, secondsLabel, statusLabel, timeAxis, timingBars, timingLabel, timingValue } from "../src/live-view.ts";
import { deferred, flushAudio } from "./audio-context-fixture.mjs";

test("milliseconds become second labels and bar lengths share one axis", () => {
  assert.equal(secondsLabel(0), "0.0초");
  assert.equal(secondsLabel(1260), "1.3초");
  assert.deepEqual(timeAxis([]).ticks.map(tick => tick.label), ["0초", "0.2초", "0.4초", "0.6초", "0.8초", "1초"]);
  assert.deepEqual(timeAxis([2300, 900]), {
    max: 2500, ticks: [0, 500, 1000, 1500, 2000, 2500].map(ms => ({ ms, label: `${ms / 1000}초` })),
  });
  assert.equal(timeAxis([61000]).max, 80000);
  assert.equal(barPercent(500, 2000), 25);
  assert.equal(barPercent(0, 2000), 0);
  assert.equal(barPercent(3000, 2000), 100);
});

test("representative bars stay independent and add STT only when measured", () => {
  const bars = timingBars({ rag_first_text_ms: 800, server_first_audio_ms: 2100 }, "user_speech");
  assert.deepEqual(bars.map(bar => [bar.key, bar.ms, bar.text]), [
    ["v_detect", null, "측정 중"], ["v_embed", null, "측정 중"],
    ["rag_decision_ms", null, "측정 중"], ["rag_rewrite_ms", null, "측정 중"],
    ["rag_retrieval_ms", null, "측정 중"], ["rag_generation_ms", null, "측정 중"],
    ["rag_first_text_ms", 800, "0.8초"], ["first_phrase_ms", null, "측정 중"],
    ["tts_first_chunk_ms", null, "측정 중"], ["tap_to_first_sound_ms", null, "측정 중"],
    ["stop_to_submit_ms", null, "측정 중"], ["submit_to_first_audio_ms", null, "측정 중"],
    ["server_first_audio_ms", 2100, "2.1초"],
  ]);
  const spoken = timingBars({ stt_ms: 640 }, "user_speech");
  assert.equal(spoken.length, 14);
  assert.deepEqual(spoken[9], { key: "stt_ms", label: "음성 인식(Core STT)", ms: 640, text: "0.6초" });
});

test("RAG stage bars show their own values without a sum and stay pending when a stage did not run", () => {
  const bars = timingBars({ rag_decision_ms: 300, rag_retrieval_ms: 450, rag_generation_ms: 2400 }, "user_speech");
  assert.deepEqual(bars.slice(2, 7).map(bar => [bar.label, bar.ms, bar.text]), [
    ["RAG · Decision Model", 300, "0.3초"],
    ["RAG · Query Rewriting", null, "측정 중"],
    ["RAG · Retrieval", 450, "0.5초"],
    ["RAG · 최종 해설 생성(TTS 대기 포함)", 2400, "2.4초"],
    ["RAG 첫 텍스트", null, "측정 중"],
  ]);
  assert.ok(!bars.some(bar => bar.ms === 3150));
  assert.equal(timingLabel("rag_rewrite_ms"), "RAG · Query Rewriting");
  assert.deepEqual(timingBars({}, "auto_commentary").slice(2, 6).map(bar => [bar.ms, bar.text]),
    Array(4).fill([null, "측정 중"]));
});

test("Vision bars show their own values and mark question turns as based on the previous frame", () => {
  const labels = ["Vision · 인식(작품 검출)", "Vision · 검색(대상 선택·크롭·임베딩·DB 검색)"];
  const timings = { v_detect: 380, v_embed: 0.2 };
  const vision = trigger => timingBars(timings, trigger).slice(0, 2).map(bar => [bar.label, bar.ms, bar.text]);
  assert.deepEqual(vision("auto_commentary"), [[labels[0], 380, "0.4초"], [labels[1], 0.2, "0.0초"]]);
  assert.deepEqual(vision("user_speech"),
    [[`${labels[0]} (직전 프레임 기준)`, 380, "0.4초"], [`${labels[1]} (직전 프레임 기준)`, 0.2, "0.0초"]]);
  assert.ok(!timingBars(timings, "user_speech").some(bar => bar.ms === 380.2));
  assert.deepEqual(timingBars({}, "auto_commentary").slice(0, 2).map(bar => [bar.ms, bar.text]),
    Array(2).fill([null, "측정 중"]));
  assert.deepEqual(["v_detect", "v_embed"].map(timingLabel), labels);
});

const voiceBars = (timings, trigger = "user_speech") =>
  timingBars(timings, trigger).filter(bar => bar.label.startsWith("Voice · "));

test("glasses voice bars add only the two consecutive intervals", () => {
  const bars = voiceBars({
    stop_to_submit_ms: 600, submit_to_first_schedule_ms: 1500, submit_to_first_audio_ms: 1400,
    server_first_audio_ms: 1100,
  });
  assert.deepEqual(bars.map(bar => [bar.label, bar.ms, bar.text]), [
    ["Voice · 두 번째 탭 → 첫 소리 (재생이 끝난 뒤 표시)", 2100, "2.1초"],
    ["Voice · 질문 제출 (재생이 끝난 뒤 표시)", 600, "0.6초"],
    ["Voice · 제출 → 첫 음성 수신 (재생이 끝난 뒤 표시)", 1400, "1.4초"],
    ["Voice · 서버 첫 음성 송신 (턴 시작부터 누적)", 1100, "1.1초"],
  ]);
  for (const timings of [{ stop_to_submit_ms: 600 }, { submit_to_first_schedule_ms: 1500 }]) {
    assert.deepEqual([voiceBars(timings)[0].ms, voiceBars(timings)[0].text], [null, "측정 중"]);
  }
  assert.equal(voiceBars({ stop_to_submit_ms: 0, submit_to_first_schedule_ms: 0 })[0].ms, 0);
});

test("auto commentary has no question submission values", () => {
  const bars = voiceBars({ aim_to_first_schedule_ms: 900 }, "auto_commentary");
  assert.deepEqual(bars.map(bar => [bar.ms, bar.text]),
    [[null, "해당 없음"], [null, "해당 없음"], [null, "해당 없음"], [null, "측정 중"]]);
});

test("the prepared script note applies only to near-zero text stages of auto commentary", () => {
  const timings = { rag_first_text_ms: 0.4, first_phrase_ms: 0, tts_first_chunk_ms: 0, server_first_audio_ms: 900 };
  const pending = Array(6).fill("측정 중");
  assert.deepEqual(timingBars(timings, "auto_commentary").map(bar => bar.text),
    [...pending, "0.0초 (준비된 원고)", "0.0초 (준비된 원고)", "0.0초", "해당 없음", "해당 없음", "해당 없음", "0.9초"]);
  assert.deepEqual(timingBars(timings, "user_speech").map(bar => bar.text),
    [...pending, "0.0초", "0.0초", "0.0초", "측정 중", "측정 중", "측정 중", "0.9초"]);
  assert.equal(timingBars({ rag_first_text_ms: 700 }, "auto_commentary")[6].text, "0.7초");
});

test("labels map known keys, keep unknown ones and do not treat counts as time", () => {
  assert.equal(timingLabel("server_first_audio_ms"), "서버 첫 음성 송신 (턴 시작부터 누적)");
  assert.deepEqual(["stop_to_submit_ms", "submit_to_first_audio_ms", "submit_to_first_schedule_ms", "aim_to_first_schedule_ms"]
    .map(timingLabel), ["질문 제출(안경 측정)", "제출 → 첫 음성 수신(안경 측정)", "제출 → 첫 재생 예약(안경 측정)", "해설 시작(안경 측정)"]);
  assert.equal(timingLabel("new_stage_ms"), "new_stage_ms");
  assert.equal(timingLabel("constructor"), "constructor");
  assert.equal(timingValue("tts_ms", 12.5), "12.5 ms");
  assert.equal(timingValue("stt_drafts", 1), "1회");
  assert.deepEqual([null, "completed", "cancelled", "error"].map(statusLabel), ["진행 중", "완료", "취소됨", "오류"]);
});

const snapshot = (chunks, { turn = "t1", status = null, session = "s1" } = {}) =>
  ({ session_id: session, turn: { turn_id: turn, chunks, status } });

function setup(fetchChunk) {
  const requests = [];
  const played = [];
  let stops = 0;
  const audio = new LiveAudio({
    prepare() {}, play() {},
    enqueue: items => played.push(...items.map(item => item.id)),
    stop: () => { stops++; played.length = 0; },
  }, async (turnId, seq, signal) => {
    requests.push(`${turnId}/${seq}`);
    return fetchChunk ? fetchChunk(turnId, seq, signal) : new Blob(["wav"]);
  });
  const update = async value => { audio.update(value); await flushAudio(); };
  return { audio, requests, played, update, stops: () => stops };
}

test("chunks that existed when the page opened are skipped and later ones play in order", async () => {
  const { audio, requests, played, update } = setup();
  audio.enable();
  await update(snapshot(3));
  assert.deepEqual(requests, []);
  await update(snapshot(5));
  await update(snapshot(5, { status: "completed" }));
  assert.deepEqual(requests, ["t1/3", "t1/4"]);
  assert.deepEqual(played, ["s1/t1/3", "s1/t1/4"]);
});

test("a turn that starts after an empty first response plays from its first chunk", async () => {
  const { audio, requests, update } = setup();
  audio.enable();
  await update({ session_id: null, turn: null });
  await update(snapshot(2, { status: "completed" }));
  assert.deepEqual(requests, ["t1/0", "t1/1"]);
});

test("a new turn or a cancelled or failed turn drops what was queued", async () => {
  for (const status of ["cancelled", "error"]) {
    const { audio, requests, played, update, stops } = setup();
    audio.enable();
    await update({ session_id: "s1", turn: null });
    await update(snapshot(1));
    let before = stops();
    await update(snapshot(1, { turn: "t2" }));
    assert.ok(stops() > before);
    assert.deepEqual(played, ["s1/t2/0"]);
    before = stops();
    await update(snapshot(3, { turn: "t2", status }));
    assert.ok(stops() > before);
    assert.deepEqual(played, []);
    assert.deepEqual(requests, ["t1/0", "t2/0"]);
  }
});

test("chunks arriving while sound is off are never replayed", async () => {
  const { audio, requests, played, update } = setup();
  await update({ session_id: "s1", turn: null });
  await update(snapshot(2));
  audio.enable();
  await update(snapshot(3));
  assert.deepEqual(requests, ["t1/2"]);
  audio.disable();
  assert.deepEqual(played, []);
  await update(snapshot(4));
  audio.enable();
  await update(snapshot(4));
  assert.deepEqual(requests, ["t1/2"]);
});

test("a fetch that finishes after the turn changed is discarded", async () => {
  const gate = deferred();
  let signal;
  const { audio, played, update } = setup((turnId, _seq, current) => {
    if (turnId !== "t1") return new Blob(["new"]);
    signal = current;
    return gate.promise;
  });
  audio.enable();
  await update({ session_id: "s1", turn: null });
  await update(snapshot(1));
  await update(snapshot(1, { turn: "t2" }));
  assert.equal(signal.aborted, true);
  gate.resolve(new Blob(["late"]));
  await flushAudio();
  assert.deepEqual(played, ["s1/t2/0"]);
});

test("a failed fetch is retried on the next poll and a missing chunk is skipped", async () => {
  let failures = 1;
  const { audio, requests, played, update } = setup((_turnId, seq) => {
    if (failures-- > 0) throw new Error("offline");
    return seq === 0 ? null : new Blob(["wav"]);
  });
  audio.enable();
  await update({ session_id: "s1", turn: null });
  await update(snapshot(2));
  assert.deepEqual(played, []);
  await update(snapshot(2));
  assert.deepEqual(requests, ["t1/0", "t1/0", "t1/1"]);
  assert.deepEqual(played, ["s1/t1/1"]);
});

test("detection frame box becomes clipped percentages with a name and confidence label", () => {
  assert.deepEqual(boxPercent({ x1: 0.25, y1: 0.2, x2: 0.75, y2: 0.9, conf: 0.912 }), { left: 25, top: 20, width: 50, height: 70 });
  assert.deepEqual(boxPercent({ x1: -0.1, y1: 0.5, x2: 1.2, y2: 0.4, conf: 0.5 }), { left: 0, top: 50, width: 100, height: 0 });
  const frame = { version: 1, artwork_id: "756_27555", title: "아테나/미네르바", image: "/api/live/frame/1",
    box: { x1: 0, y1: 0, x2: 1, y2: 1, conf: 0.912 } };
  assert.equal(frameLabel(frame), "아테나/미네르바 · 0.91");
  assert.equal(frameLabel({ ...frame, title: null, box: null }), "756_27555");
});
