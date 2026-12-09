import assert from "node:assert/strict";
import { test } from "node:test";
import { LiveAudio } from "../src/live-audio.ts";
import { barPercent, boxPercent, frameLabel, secondsLabel, statusLabel, timeAxis, timingBars, timingGroups, timingLabel, timingValue } from "../src/live-view.ts";
import { deferred, flushAudio } from "./audio-context-fixture.mjs";

test("milliseconds become second labels and bar lengths share one axis", () => {
  assert.equal(secondsLabel(0), "0.000초");
  assert.equal(secondsLabel(1260), "1.260초");
  assert.equal(secondsLabel(806.6), "0.807초");
  assert.deepEqual(timeAxis([]).ticks.map(tick => tick.label), ["0초", "0.2초", "0.4초", "0.6초", "0.8초", "1초"]);
  assert.deepEqual(timeAxis([2300, 900]), {
    max: 2500, ticks: [0, 500, 1000, 1500, 2000, 2500].map(ms => ({ ms, label: `${ms / 1000}초` })),
  });
  assert.equal(timeAxis([61000]).max, 80000);
  assert.equal(barPercent(500, 2000), 25);
  assert.equal(barPercent(0, 2000), 0);
  assert.equal(barPercent(3000, 2000), 100);
});

const view = groups => groups.map(group => [group.key, group.bars.map(bar => [bar.key, bar.ms, bar.text])]);

test("bars are grouped as perceived, Vision, RAG and Voice and STT appears only when measured", () => {
  const groups = timingGroups({ rag_first_text_ms: 800, server_first_audio_ms: 2100 }, "user_speech");
  assert.deepEqual(groups.map(group => group.title), ["체감 시간", "Vision", "RAG", "Voice"]);
  assert.deepEqual(view(groups), [
    ["perceived", [["tap_to_first_sound_ms", null, "측정 중"]]],
    ["vision", [["v_detect", null, "측정 중"], ["v_embed", null, "측정 중"]]],
    ["rag", [["rag_decision_ms", null, "측정 중"], ["rag_rewrite_ms", null, "측정 중"], ["rag_retrieval_ms", null, "측정 중"],
      ["rag_generation_ms", null, "측정 중"], ["rag_first_text_ms", 800, "0.800초"], ["first_phrase_ms", null, "측정 중"]]],
    ["voice", [["tts_first_chunk_ms", null, "측정 중"], ["stop_to_submit_ms", null, "측정 중"],
      ["submit_to_first_audio_ms", null, "측정 중"], ["server_first_audio_ms", 2100, "2.100초"]]],
  ]);
  const voice = timingGroups({ stt_ms: 640 }, "user_speech")[3].bars;
  assert.deepEqual(voice[0], { key: "stt_ms", label: "음성 인식(Core STT)", ms: 640, text: "0.640초" });
  assert.equal(timingBars({ stt_ms: 640 }, "user_speech").length, 14);
});

test("RAG stage bars show their own values without a sum and stay pending when a stage did not run", () => {
  const rag = timingGroups({ rag_decision_ms: 300, rag_retrieval_ms: 450, rag_generation_ms: 2400 }, "user_speech")[2];
  assert.deepEqual(rag.bars.slice(0, 5).map(bar => [bar.label, bar.ms, bar.text]), [
    ["Decision Model", 300, "0.300초"],
    ["Query Rewriting", null, "측정 중"],
    ["Retrieval", 450, "0.450초"],
    ["최종 해설 생성(TTS 대기 포함)", 2400, "2.400초"],
    ["RAG 첫 텍스트", null, "측정 중"],
  ]);
  assert.ok(!rag.bars.some(bar => bar.ms === 3150));
  assert.equal(timingLabel("rag_rewrite_ms"), "RAG · Query Rewriting");
});

test("Vision bars show their own values and the note tells which frame they come from", () => {
  const timings = { v_detect: 380, v_embed: 0.2 };
  const vision = trigger => timingGroups(timings, trigger)[1];
  assert.deepEqual(vision("auto_commentary").bars.map(bar => [bar.label, bar.ms, bar.text]),
    [["인식(작품 검출)", 380, "0.380초"], ["검색(대상 선택·크롭·임베딩·DB 검색)", 0.2, "0.000초"]]);
  assert.equal(vision("auto_commentary").note, "작품을 인식한 프레임 기준");
  assert.equal(vision("user_speech").note, "질문 직전에 본 프레임 기준");
  assert.deepEqual(["v_detect", "v_embed"].map(timingLabel), ["Vision · 인식(작품 검출)", "Vision · 검색(대상 선택·크롭·임베딩·DB 검색)"]);
});

test("perceived time: question adds the two consecutive glasses intervals, commentary uses the aim measurement", () => {
  const question = timings => timingGroups(timings, "user_speech")[0].bars[0];
  assert.deepEqual(question({ stop_to_submit_ms: 600, submit_to_first_schedule_ms: 1500 }),
    { key: "tap_to_first_sound_ms", label: "질문: 두 번째 탭 → 첫 소리", ms: 2100, text: "2.100초" });
  for (const timings of [{ stop_to_submit_ms: 600 }, { submit_to_first_schedule_ms: 1500 }]) {
    assert.deepEqual([question(timings).ms, question(timings).text], [null, "측정 중"]);
  }
  assert.equal(question({ stop_to_submit_ms: 0, submit_to_first_schedule_ms: 0 }).ms, 0);
  const commentary = timingGroups({ aim_to_first_schedule_ms: 2345.6 }, "auto_commentary")[0];
  assert.deepEqual(commentary.bars, [{ key: "aim_to_first_schedule_ms", label: "해설 시작: 작품 주시 → 첫 소리", ms: 2345.6, text: "2.346초" }]);
  assert.match(commentary.note, /최대 1초/);
});

test("glasses voice bars: question values per interval, none for auto commentary", () => {
  const timings = { stop_to_submit_ms: 600, submit_to_first_schedule_ms: 1500, submit_to_first_audio_ms: 1400, server_first_audio_ms: 1100 };
  assert.deepEqual(timingGroups(timings, "user_speech")[3].bars.map(bar => [bar.label, bar.ms, bar.text]), [
    ["TTS 첫 조각", null, "측정 중"],
    ["질문 제출", 600, "0.600초"],
    ["제출 → 첫 음성 수신", 1400, "1.400초"],
    ["서버 첫 음성 송신 (턴 시작부터 누적)", 1100, "1.100초"],
  ]);
  assert.deepEqual(timingGroups(timings, "auto_commentary")[3].bars.map(bar => bar.text),
    ["측정 중", "해당 없음", "해당 없음", "1.100초"]);
});

test("the prepared script note applies only to near-zero text stages of auto commentary", () => {
  const timings = { rag_first_text_ms: 0.4, first_phrase_ms: 0, tts_first_chunk_ms: 0, server_first_audio_ms: 900 };
  const rag = trigger => timingGroups(timings, trigger)[2].bars.slice(4).map(bar => bar.text);
  assert.deepEqual(rag("auto_commentary"), ["0.000초 (준비된 원고)", "0.000초 (준비된 원고)"]);
  assert.deepEqual(rag("user_speech"), ["0.000초", "0.000초"]);
  assert.equal(timingGroups({ rag_first_text_ms: 700 }, "auto_commentary")[2].bars[4].text, "0.700초");
});

test("labels map known keys, keep unknown ones and do not treat counts as time", () => {
  assert.equal(timingLabel("server_first_audio_ms"), "서버 첫 음성 송신 (턴 시작부터 누적)");
  assert.deepEqual(["stop_to_submit_ms", "submit_to_first_audio_ms", "submit_to_first_schedule_ms", "aim_to_first_schedule_ms"]
    .map(timingLabel), ["질문 제출(안경 측정)", "제출 → 첫 음성 수신(안경 측정)", "제출 → 첫 재생 예약(안경 측정)", "체감 해설 시작: 작품 주시 → 첫 소리(안경 측정)"]);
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
