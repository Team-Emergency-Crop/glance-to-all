import assert from "node:assert/strict";
import { test } from "node:test";
import { CoreAudioSocket, decodeCoreAudioFrame } from "../src/playback/core-socket.ts";
import { AudioReceiver } from "../src/playback/receiver.ts";
import { encodeMonoWav } from "../src/vad/wav.ts";
import { VisitSession } from "../src/visit-session.ts";
import { VadSession } from "../src/vad/vad.ts";
import { SpeechInput } from "../src/playback/speech-input.ts";

function audioFrame(overrides = {}, wav = encodeMonoWav(new ArrayBuffer(320), 16000)) {
  const header = new TextEncoder().encode(JSON.stringify({
    session_id: "s1", turn_id: "t1", chunk_seq: 0, mime_type: "audio/wav",
    sample_rate_hz: 16000, sample_count: 160, duration_ms: 10, ...overrides,
  }));
  const frame = new Uint8Array(4 + header.length + wav.byteLength);
  new DataView(frame.buffer).setUint32(0, header.length, false);
  frame.set(header, 4);
  frame.set(new Uint8Array(wav), 4 + header.length);
  return frame.buffer;
}

test("Core audio frame reads big-endian header and checks WAV metadata and bounds", () => {
  const decoded = decodeCoreAudioFrame(audioFrame());
  assert.equal(decoded.audio.type, "audio/wav");
  assert.equal(decoded.audio.size, 364);
  assert.deepEqual([decoded.sessionId, decoded.turnId, decoded.index], ["s1", "t1", 0]);
  for (const changes of [
    { chunk_seq: -1 }, { mime_type: "audio/mp3" }, { sample_rate_hz: 24000, duration_ms: 160 / 24 },
    { sample_count: 161, duration_ms: 10.0625 }, { duration_ms: 11 }, { session_id: "" },
  ]) assert.throws(() => decodeCoreAudioFrame(audioFrame(changes)));
  assert.throws(() => decodeCoreAudioFrame(new ArrayBuffer(3)));
  const wrongLength = audioFrame();
  new DataView(wrongLength).setUint32(0, 4097, false);
  assert.throws(() => decodeCoreAudioFrame(wrongLength));
  assert.throws(() => decodeCoreAudioFrame(audioFrame({}, new ArrayBuffer(44))));
  const truncated = audioFrame().slice(0, -1);
  assert.throws(() => decodeCoreAudioFrame(truncated));
});

async function scenario(run) {
  const original = Object.getOwnPropertyDescriptor(globalThis, "WebSocket");
  const sockets = [];
  class Socket {
    static OPEN = 1;
    readyState = 1;
    bufferedAmount = 0;
    sent = [];
    failSend = false;
    constructor() { sockets.push(this); }
    send(data) { if (this.failSend) throw new Error("closed"); this.sent.push(data); }
    close() { this.readyState = 3; this.onclose?.(); }
    message(data) { this.onmessage({ data: typeof data === "object" && !(data instanceof ArrayBuffer) ? JSON.stringify(data) : data }); }
  }
  Object.defineProperty(globalThis, "WebSocket", { configurable: true, value: Socket });
  const items = [];
  const states = [];
  const errors = [];
  const transcripts = [];
  const timings = [];
  const logs = [];
  let plays = 0;
  const receiver = new AudioReceiver({
    enqueue(entries) { items.push(...entries); }, play() { plays++; }, stop() { items.length = 0; },
    pause() {}, resume() {},
  }, {
    onChange(snapshot) { core.observeReceiverState(snapshot); speech.observeReceiverState(snapshot); },
  });
  const core = new CoreAudioSocket(receiver, {
    onState: state => states.push(state), onError: message => errors.push(message),
    onTranscript: text => transcripts.push(text),
    onTimings: snapshot => timings.push(snapshot),
    onLog: message => logs.push(message),
  });
  const speech = new SpeechInput(core, receiver);
  core.connect("ws://local/ws/session");
  const ws = sockets[0];
  ws.message({ type: "session.created", session_id: "s1" });
  let seq = 0;
  const emit = (type, payload, session_id = "s1") => ws.message({ type, payload, session_id, seq: seq++ });
  try { await run({ core, speech, ws, sockets, receiver, items, states, errors, transcripts, timings, logs, emit, plays: () => plays }); }
  finally {
    core.dispose();
    if (original) Object.defineProperty(globalThis, "WebSocket", original);
    else delete globalThis.WebSocket;
  }
}
const segment = (audio = new Float32Array([0.5, -0.5, 0])) => ({ audio, sampleRate: 16000, durationMs: audio.length / 16 });

test("review receives EOF silently and rejection completes the original Core turn after playback", () => scenario(({ speech, ws, emit, receiver, items }) => {
  emit("turn_start", { turn_id: "t1", artwork_id: "art-a" }); ws.message(audioFrame());
  speech.start(true); speech.end(segment());
  const reviewId = speech.snapshot.id;
  emit("turn_end", { turn_id: "t1", total_chunks: 1 });
  assert.equal(receiver.snapshot.state, "draining");
  assert.equal(ws.sent.length, 0);
  assert.equal(speech.resolve(reviewId, false), true);
  receiver.observePlaybackEvent("started", items[0]);
  receiver.observePlaybackEvent("ended", items[0]);
  assert.deepEqual(ws.sent.map(JSON.parse), [{ type: "playback_end", turn_id: "t1" }]);
}));

test("review acceptance sends the legacy start, PCM and end only after the verdict", () => scenario(({ speech, ws, emit, receiver, items }) => {
  emit("turn_start", { turn_id: "t1", artwork_id: "art-a" }); ws.message(audioFrame());
  speech.start(true); speech.end(segment()); emit("turn_end", { turn_id: "t1", total_chunks: 1 });
  assert.equal(ws.sent.length, 0);
  assert.equal(speech.resolve(speech.snapshot.id, true), true);
  assert.equal(JSON.parse(ws.sent[0]).type, "speech_start");
  assert.ok(ws.sent[1] instanceof ArrayBuffer);
  assert.equal(JSON.parse(ws.sent[2]).type, "speech_end");
  assert.equal(items.length, 0);
  assert.equal(receiver.snapshot.state, "cancelled");
}));

test("a Core cancellation invalidates a pending manual verdict", () => scenario(({ speech, ws, emit }) => {
  emit("turn_start", { turn_id: "t1" }); ws.message(audioFrame()); speech.start(true); speech.end(segment());
  const id = speech.snapshot.id;
  emit("turn_cancel", { turn_id: "t1", reason: "artwork_changed" });
  assert.equal(speech.snapshot.state, "idle");
  assert.equal(speech.resolve(id, false), false);
  assert.equal(speech.resolve(id, true), false);
  assert.equal(ws.sent.length, 0);
}));

test("a candidate begun before recognition never interrupts narration after recognition", () => scenario(async ({ core, ws, emit, receiver, items }) => {
  let recognized = false;
  let options;
  const vad = new VadSession({
    canStartSpeech: () => recognized,
    onSpeechStart() {},
    onSpeechRealStart: () => core.speechStart(),
    onSpeechEnd: audio => core.speechEnd(audio),
    onVADMisfire() {}, onState() {}, onProbability() {}, onError() {}, onLog() {},
  }, async value => {
    options = value;
    return { async start() {}, reset() {}, async dispose() {} };
  });
  try {
    await vad.start({
      stream: { getAudioTracks: () => [{ readyState: "live", muted: false }] },
      audioContext: { state: "running" },
    });
    options.onSpeechStart();
    recognized = true;
    emit("turn_start", { turn_id: "t1" });
    ws.message(audioFrame());
    options.onSpeechRealStart();
    options.onSpeechEnd(new Float32Array(16000));
    assert.equal(ws.sent.length, 0);
    assert.equal(receiver.snapshot.ref.turnId, "t1");
    assert.equal(items.length, 1);

    options.onSpeechStart();
    options.onSpeechRealStart();
    options.onSpeechRealStart();
    assert.equal(JSON.parse(ws.sent[0]).type, "speech_start");
    assert.equal(ws.sent.length, 1);
    assert.equal(items.length, 0);
    options.onSpeechEnd(new Float32Array(16000));
    assert.ok(ws.sent[1] instanceof ArrayBuffer);
    assert.equal(JSON.parse(ws.sent[2]).type, "speech_end");
  } finally { await vad.dispose(); }
}));

test("event logs correlate narration lifecycle and error stage without exposing extra provider fields", () => scenario(({ emit, ws, logs, errors }) => {
  emit("turn_start", { turn_id: "t1", artwork_id: "art-a" });
  emit("turn_cancel", { turn_id: "t1", reason: "artwork_changed" });
  emit("turn_start", { turn_id: "t2", artwork_id: "art-b" });
  ws.message(audioFrame({ turn_id: "t2" }));
  emit("turn_end", { turn_id: "t2", total_chunks: 1 });
  emit("error", {
    turn_id: "t2", artwork_id: "art-b", stage: "tts", code: "RATE_LIMIT",
    message: "사용 한도", retryable: true, provider_body: "private-detail",
  });
  assert.match(logs[0], /auto_commentary.*세션=s1.*작품=art-a.*턴=t1/);
  assert.match(logs[1], /턴=t1.*artwork_changed/);
  assert.match(logs[3], /턴=t2.*WAV=1개/);
  assert.equal(errors[0], "RATE_LIMIT: 사용 한도 · 단계=tts · 작품=art-b · 턴=t2 · 재시도 가능=true");
  assert.equal(errors[0].includes("private-detail"), false);
  const before = logs.length;
  emit("turn_cancel", { turn_id: "t1", reason: "barge_in" });
  assert.equal(logs.length, before);
  assert.equal(ws.sent.length, 0);
}));

for (const trigger of ["auto_commentary", "user_speech"]) {
  test(`VAD candidates and short misfires preserve ${trigger}; confirmed speech interrupts once`, () => scenario(async ({ core, ws, emit, receiver, items, timings }) => {
    const utteranceId = trigger === "user_speech" ? core.speechStart() : null;
    emit("turn_start", { turn_id: "t1", client_utterance_id: utteranceId });
    if (utteranceId) core.speechEnd(segment());
    ws.message(audioFrame());
    const sentBefore = ws.sent.length;
    let options;
    const vad = new VadSession({
      onSpeechStart() {},
      onSpeechRealStart: () => core.speechStart(),
      onSpeechEnd: audio => core.speechEnd(audio),
      onVADMisfire() {},
      onSpeechDiscarded: () => core.discardSpeech(),
      onState() {}, onProbability() {}, onError() {}, onLog() {},
    }, async value => {
      options = value;
      return { async start() {}, reset() {}, async dispose() {} };
    });
    try {
      await vad.start({
        stream: { getAudioTracks: () => [{ readyState: "live", muted: false }] },
        audioContext: { state: "running" },
      });
      options.onSpeechStart();
      options.onVADMisfire();
      assert.equal(ws.sent.length, sentBefore);
      assert.equal(receiver.snapshot.ref.turnId, "t1");
      assert.equal(receiver.snapshot.state, "receiving");
      assert.equal(items.length, 1);
      assert.equal(timings.at(-1).status, "running");
      options.onSpeechStart();
      options.onSpeechRealStart();
      options.onSpeechRealStart();
      assert.equal(items.length, 0);
      assert.equal(receiver.snapshot.state, "cancelled");
      assert.equal(ws.sent.length, sentBefore + 1);
      const start = JSON.parse(ws.sent.at(-1));
      assert.equal(start.type, "speech_start");
      emit("turn_start", { turn_id: "t2", client_utterance_id: start.client_utterance_id });
      const audio = new Float32Array([0.5, -0.5, 0]);
      options.onSpeechEnd(audio);
      assert.ok(ws.sent.at(-2) instanceof ArrayBuffer);
      assert.equal(ws.sent.at(-2).byteLength, audio.byteLength / 2);
      assert.deepEqual(JSON.parse(ws.sent.at(-1)), {
        type: "speech_end", client_utterance_id: start.client_utterance_id, byte_length: 6,
      });
    } finally { await vad.dispose(); }
  }));
}

test("turn latency starts at question submission, merges server stages and ends at actual playback completion", t => {
  let now = 0;
  t.mock.method(performance, "now", () => now);
  return scenario(({ core, ws, emit, receiver, items, timings }) => {
    const id = core.speechStart();
    emit("turn_start", { turn_id: "t1", client_utterance_id: id, artwork_id: "A001" });
    now = 100;
    core.speechEnd(segment());
    now = 300;
    emit("transcript", { turn_id: "t1", text: "question", timings: { stt_ms: 150 } });
    now = 700;
    ws.message(audioFrame({ timings: { rag_first_text_ms: 200, tts_first_chunk_ms: 100 } }));
    now = 750;
    receiver.observePlaybackEvent("started", items[0]);
    assert.equal(timings.at(-1).firstAudioMs, 600);
    assert.equal(timings.at(-1).artworkId, "A001");
    assert.equal(timings.at(-1).firstPlaybackMs, 650);
    assert.equal(timings.at(-1).receiveToPlayMs, 50);
    assert.deepEqual(timings.at(-1).server, { stt_ms: 150, rag_first_text_ms: 200, tts_first_chunk_ms: 100 });
    emit("turn_end", { turn_id: "t1", total_chunks: 1, timings: { tts_first_ms: 250, tts_ms: 250, server_elapsed_ms: 600 } });
    assert.equal(timings.at(-1).status, "running");
    receiver.observePlaybackEvent("ended", items[0]);
    assert.equal(timings.at(-1).status, "completed");
    assert.equal(timings.at(-1).server.server_elapsed_ms, 600);
    assert.equal(timings.at(-1).server.tts_first_chunk_ms, 100);
    assert.equal(timings.at(-1).server.tts_first_ms, 250);
    assert.deepEqual(timings[0].server, {});
  });
});

test("automatic and legacy server latency uses turn receipt and resets previous measurements", t => {
  let now = 100;
  t.mock.method(performance, "now", () => now);
  return scenario(({ ws, emit, receiver, items, timings }) => {
    emit("turn_start", { turn_id: "t1" });
    now = 400;
    ws.message(audioFrame());
    receiver.observePlaybackEvent("started", items[0]);
    emit("turn_end", { turn_id: "t1", total_chunks: 1 });
    receiver.observePlaybackEvent("ended", items[0]);
    assert.equal(timings.at(-1).trigger, "auto_commentary");
    assert.equal(timings.at(-1).artworkId, null);
    assert.equal(timings.at(-1).firstPlaybackMs, 300);
    assert.deepEqual(timings.at(-1).server, {});
    emit("turn_start", { turn_id: "t2", artwork_id: "A002" });
    emit("transcript", { turn_id: "t1", text: "stale", timings: { stt_ms: 999 } });
    assert.equal(timings.at(-1).turnId, "t2");
    assert.equal(timings.at(-1).artworkId, "A002");
    assert.equal(timings.at(-1).firstPlaybackMs, undefined);
    assert.deepEqual(timings.at(-1).server, {});
  });
});

test("turn timings count received WAVs and keep the largest gap between chunks", () => scenario(({ ws, emit, receiver, items, timings }) => {
  emit("turn_start", { turn_id: "t1" });
  for (const chunk_seq of [0, 1, 2]) ws.message(audioFrame({ chunk_seq }));
  assert.equal(timings.at(-1).wavCount, 3);
  assert.equal(timings.at(-1).maxGapMs, undefined);
  receiver.observePlaybackEvent("started", items[0], 100);
  receiver.observePlaybackEvent("ended", items[0], 110);
  receiver.observePlaybackEvent("started", items[1], 109.99);
  assert.equal(timings.at(-1).maxGapMs, 0);
  receiver.observePlaybackEvent("ended", items[1], 120);
  receiver.observePlaybackEvent("started", items[2], 155);
  emit("turn_end", { turn_id: "t1", total_chunks: 3 });
  receiver.observePlaybackEvent("ended", items[2], 165);
  assert.equal(timings.at(-1).status, "completed");
  assert.equal(timings.at(-1).wavCount, 3);
  assert.equal(timings.at(-1).maxGapMs, 35);
  emit("turn_start", { turn_id: "t2" });
  assert.equal(timings.at(-1).wavCount, undefined);
  assert.equal(timings.at(-1).maxGapMs, undefined);
}));

test("a turn acknowledged after question submission keeps the submission timestamp", t => {
  let now = 0;
  t.mock.method(performance, "now", () => now);
  return scenario(({ core, emit, ws, timings }) => {
    const id = core.speechStart();
    now = 100;
    core.speechEnd(segment());
    now = 300;
    emit("turn_start", { turn_id: "t1", client_utterance_id: id });
    now = 700;
    ws.message(audioFrame());
    assert.equal(timings.at(-1).firstAudioMs, 600);
  });
});

test("error, cancellation and disconnect preserve partial latency without late updates", async () => {
  for (const status of ["error", "cancelled", "disconnected"]) await scenario(({ core, emit, ws, timings }) => {
    emit("turn_start", { turn_id: "t1" });
    emit("transcript", { turn_id: "t1", text: "q", timings: { stt_ms: 20 } });
    if (status === "error") emit("error", { turn_id: "t1", code: "RATE_LIMIT", message: "quota", timings: { tts_ms: 100 } });
    else if (status === "cancelled") core.cancel();
    else core.disconnect();
    const count = timings.length;
    assert.equal(timings.at(-1).status, status);
    assert.equal(timings.at(-1).server.stt_ms, 20);
    if (status === "error") assert.equal(timings.at(-1).server.tts_ms, 100);
    ws.message(audioFrame({ timings: { tts_ms: 999 } }));
    emit("turn_end", { turn_id: "t1", total_chunks: 1, timings: { tts_ms: 999 } });
    assert.equal(timings.length, count);
  });
});

test("optional server timings reject invalid durations and ignore future keys", async () => {
  assert.deepEqual(decodeCoreAudioFrame(audioFrame({ timings: { tts_ms: 12.3, future_ms: "ignored" } })).timings, { tts_ms: 12.3 });
  for (const timings of [[], 12, { tts_ms: -1 }, { tts_ms: "1" }, { tts_ms: null }]) {
    assert.throws(() => decodeCoreAudioFrame(audioFrame({ timings })));
  }
  await scenario(({ core, emit, errors }) => {
    emit("turn_start", { turn_id: "t1" });
    emit("turn_end", { turn_id: "t1", total_chunks: 0, timings: { tts_ms: -1 } });
    assert.equal(core.ready, false);
    assert.equal(errors.length, 1);
  });
});

test("camera consumers can read only the current connected session across close, failure and reconnect", () => scenario(({ core, ws, sockets }) => {
  assert.equal(core.sessionId, "s1");
  assert.throws(() => { core.sessionId = "forged"; }, TypeError);
  core.disconnect();
  assert.equal(core.sessionId, null);

  core.connect("ws://local/ws/session");
  assert.equal(core.sessionId, null);
  const next = sockets[1];
  next.message({ type: "session.created", session_id: "s2" });
  assert.equal(core.sessionId, "s2");
  ws.message({ type: "session.created", session_id: "old" });
  assert.equal(core.sessionId, "s2");

  next.readyState = 3;
  assert.equal(core.sessionId, null);
  next.onclose();
  assert.equal(core.sessionId, null);

  core.connect("ws://local/ws/session");
  sockets[2].message({ type: "session.created", session_id: "s3" });
  assert.equal(core.sessionId, "s3");
  sockets[2].message("{broken");
  assert.equal(core.sessionId, null);

  core.connect("ws://local/ws/session");
  sockets[3].message({ type: "session.created", session_id: "s4" });
  core.dispose();
  assert.equal(core.sessionId, null);
}));

test("sends one raw PCM buffer before matching end; Core issues turn and output EOF waits for playback", () => scenario(env => {
  const { core, ws, emit, receiver, items, transcripts } = env;
  const id = core.speechStart();
  emit("turn_start", { turn_id: "t1", client_utterance_id: id });
  core.speechEnd(segment());
  core.speechEnd(segment());
  assert.equal(ws.sent.length, 3);
  assert.deepEqual(JSON.parse(ws.sent[0]), { type: "speech_start", client_utterance_id: id });
  assert.equal(ws.sent[1].byteLength, 6);
  assert.equal(new DataView(ws.sent[1]).getInt16(0, true), 16384);
  assert.deepEqual(JSON.parse(ws.sent[2]), { type: "speech_end", byte_length: 6, client_utterance_id: id });
  emit("transcript", { turn_id: "t1", text: "이 작품이 궁금해요" });
  ws.message(audioFrame());
  assert.equal(items.length, 1);
  assert.equal(env.plays(), 1);
  emit("turn_end", { turn_id: "t1", total_chunks: 1 });
  assert.equal(receiver.snapshot.state, "draining");
  assert.equal(ws.sent.length, 3);
  receiver.observePlaybackEvent("ended", items[0]);
  assert.equal(receiver.snapshot.state, "completed");
  assert.deepEqual(JSON.parse(ws.sent[3]), { type: "playback_end", turn_id: "t1" });
  assert.deepEqual(transcripts, ["이 작품이 궁금해요"]);
}));

for (const payload of [{ turn_id: "t1" }, { turn_id: "t1", client_utterance_id: null }]) {
  test(`automatic narration accepts ${"client_utterance_id" in payload ? "null" : "omitted"} utterance ID and waits for the last ended event`, () => scenario(env => {
    const { core, ws, emit, receiver, items, errors } = env;
    emit("turn_start", payload);
    ws.message(audioFrame());
    ws.message(audioFrame({ chunk_seq: 1 }));
    assert.equal(items.length, 2);
    assert.equal(env.plays(), 2);
    emit("turn_end", { turn_id: "t1", total_chunks: 2 });
    assert.equal(receiver.snapshot.state, "draining");
    receiver.observePlaybackEvent("ended", items[0]);
    assert.equal(receiver.snapshot.state, "draining");
    assert.deepEqual(ws.sent, []);
    receiver.observePlaybackEvent("ended", items[1]);
    assert.equal(receiver.snapshot.state, "completed");
    assert.equal(receiver.snapshot.completedCount, 2);
    assert.deepEqual(ws.sent.map(JSON.parse), [{ type: "playback_end", turn_id: "t1" }]);
    core.observeReceiverState(receiver.snapshot);
    receiver.observePlaybackEvent("ended", items[1]);
    emit("turn_end", { turn_id: "t1", total_chunks: 2 });
    assert.equal(ws.sent.length, 1);
    assert.deepEqual(errors, []);
  }));
}

test("playback_end waits for EOF even when all WAVs have already ended", () => scenario(({ ws, emit, receiver, items }) => {
  emit("turn_start", { turn_id: "t1", client_utterance_id: null, trigger: "auto_commentary", artwork_id: "A" });
  ws.message(audioFrame());
  receiver.observePlaybackEvent("ended", items[0]);
  assert.equal(receiver.snapshot.state, "receiving");
  assert.deepEqual(ws.sent, []);
  ws.message(audioFrame({ chunk_seq: 1 }));
  receiver.observePlaybackEvent("ended", items[1]);
  assert.deepEqual(ws.sent, []);
  emit("turn_end", { turn_id: "t1", total_chunks: 2 });
  assert.deepEqual(ws.sent.map(JSON.parse), [{ type: "playback_end", turn_id: "t1" }]);
}));

for (const reason of ["local_stop", "speech_start", "turn_cancel", "error", "playback_error", "wrong_count", "disconnect", "replacement"]) {
  test(`playback_end is not sent for ${reason} or its delayed completion`, () => scenario(({ core, ws, emit, receiver, items }) => {
    emit("turn_start", { turn_id: "t1" });
    ws.message(audioFrame());
    const old = items[0];
    emit("turn_end", { turn_id: "t1", total_chunks: reason === "wrong_count" ? 2 : 1 });
    if (reason === "local_stop") core.cancel();
    else if (reason === "speech_start") core.speechStart();
    else if (reason === "turn_cancel") emit("turn_cancel", { turn_id: "t1", reason: "artwork_changed" });
    else if (reason === "error") emit("error", { turn_id: "t1", code: "TTS_FAILED", message: "failed" });
    else if (reason === "playback_error") receiver.observePlaybackEvent("error", old);
    else if (reason === "disconnect") core.disconnect();
    else if (reason === "replacement") emit("turn_start", { turn_id: "next", trigger: "auto_commentary", artwork_id: "B" });
    receiver.observePlaybackEvent("ended", old);
    emit("turn_end", { turn_id: "t1", total_chunks: 1 });
    core.observeReceiverState(receiver.snapshot);
    assert.equal(ws.sent.some(event => JSON.parse(event).type === "playback_end"), false);
    if (reason === "replacement") {
      ws.message(audioFrame({ turn_id: "next" }));
      emit("turn_end", { turn_id: "next", total_chunks: 1 });
      receiver.observePlaybackEvent("ended", items[0]);
      assert.deepEqual(ws.sent.map(JSON.parse), [{ type: "playback_end", turn_id: "next" }]);
    }
  }));
}

const aborts = ws => ws.sent.map(JSON.parse).filter(event => event.type === "playback_abort");

test("a playback error sends playback_abort(error) once for the turn and never playback_end", () => scenario(({ core, ws, emit, receiver, items }) => {
  emit("turn_start", { turn_id: "t1", client_utterance_id: null, trigger: "auto_commentary", artwork_id: "A" });
  ws.message(audioFrame());
  receiver.observePlaybackEvent("error", items[0]);
  core.observeReceiverState(receiver.snapshot);
  receiver.observePlaybackEvent("ended", items[0]);
  emit("turn_end", { turn_id: "t1", total_chunks: 1 });
  core.observeReceiverState(receiver.snapshot);
  core.notifyStopped("user_stop"); // 오류 뒤의 중단은 같은 턴에 두 번째 통지를 보내지 않는다.
  assert.deepEqual(ws.sent.map(JSON.parse), [{ type: "playback_abort", turn_id: "t1", outcome: "error", reason: "playback_error" }]);
}));

test("a Core error or user speech stop is not a playback error and sends no playback_abort", () => scenario(({ core, ws, emit, receiver }) => {
  emit("turn_start", { turn_id: "t1" });
  ws.message(audioFrame());
  emit("error", { turn_id: "t1", code: "TTS_FAILED", message: "failed" });
  core.observeReceiverState(receiver.snapshot);
  core.speechStart();
  core.observeReceiverState(receiver.snapshot);
  assert.deepEqual(aborts(ws), []);
}));

test("an explicit stop sends playback_abort(stopped) once only while a turn is playing", () => scenario(({ core, ws, emit, receiver, items }) => {
  core.notifyStopped("user_stop");
  assert.deepEqual(ws.sent, []);
  emit("turn_start", { turn_id: "t1", client_utterance_id: null, trigger: "auto_commentary", artwork_id: "A" });
  ws.message(audioFrame());
  core.notifyStopped("user_stop");
  core.notifyStopped("user_stop");
  core.cancel();
  assert.deepEqual(aborts(ws), [{ type: "playback_abort", turn_id: "t1", outcome: "stopped", reason: "user_stop" }]);
  receiver.observePlaybackEvent("ended", items[0]);
  assert.equal(ws.sent.some(event => JSON.parse(event).type === "playback_end"), false);
}));

test("receiver completion outside the active Core turn or session cannot send playback_end", () => scenario(({ core, ws, emit, receiver, items }) => {
  const mock = { sessionId: "s1", turnId: "mock", artworkContextVersion: 0 };
  receiver.activate(mock);
  receiver.finish(mock, 0);
  assert.deepEqual(ws.sent, []);
  emit("turn_start", { turn_id: "t1" });
  ws.message(audioFrame());
  emit("turn_end", { turn_id: "t1", total_chunks: 1 });
  core.observeReceiverState({ ...receiver.snapshot, state: "completed", ref: { ...mock, turnId: "t1", sessionId: "old-session" } });
  core.observeReceiverState({ ...receiver.snapshot, state: "completed", ref: mock });
  assert.deepEqual(ws.sent, []);
  receiver.observePlaybackEvent("ended", items[0]);
  assert.deepEqual(ws.sent.map(JSON.parse), [{ type: "playback_end", turn_id: "t1" }]);
}));

test("playback_end send failure disconnects safely and is not retried by late completion", () => scenario(({ core, ws, emit, receiver, items, states, errors }) => {
  emit("turn_start", { turn_id: "t1" });
  ws.message(audioFrame());
  emit("turn_end", { turn_id: "t1", total_chunks: 1 });
  const old = items[0];
  ws.failSend = true;
  assert.doesNotThrow(() => receiver.observePlaybackEvent("ended", old));
  assert.equal(core.ready, false);
  assert.equal(states.at(-1), "error");
  assert.equal(errors.length, 1);
  receiver.observePlaybackEvent("ended", old);
  core.observeReceiverState(receiver.snapshot);
  assert.deepEqual(ws.sent, []);
}));

test("turn_start rejects malformed IDs instead of treating them as automatic narration", async () => {
  const invalid = [
    ...["", 0, false, {}, [], "x".repeat(129)].map(client_utterance_id => ({ turn_id: "t1", client_utterance_id })),
    ...["", null, 3].map(turn_id => ({ turn_id })),
    {},
  ];
  for (const payload of invalid) await scenario(({ core, emit, errors }) => {
    emit("turn_start", payload);
    assert.equal(core.ready, false);
    assert.equal(errors.length, 1);
  });
});

test("question IDs stay matched and pending questions take priority over automatic narration", () => scenario(({ core, ws, emit, receiver, items, errors }) => {
  const id = core.speechStart();
  emit("turn_start", { turn_id: "wrong", client_utterance_id: "other" });
  emit("turn_start", { turn_id: "auto-recording", client_utterance_id: null });
  assert.equal(receiver.snapshot.ref, null);
  emit("turn_start", { turn_id: "t1", client_utterance_id: id });
  core.speechEnd(segment());
  emit("turn_start", { turn_id: "auto-pending" });
  assert.equal(receiver.snapshot.ref.turnId, "t1");
  ws.message(audioFrame());
  emit("turn_end", { turn_id: "t1", total_chunks: 1 });
  receiver.observePlaybackEvent("ended", items[0]);
  assert.equal(receiver.snapshot.state, "completed");

  emit("turn_start", { turn_id: "auto-next" });
  emit("turn_start", { turn_id: "stale-question", client_utterance_id: id });
  assert.equal(receiver.snapshot.ref.turnId, "auto-next");
  ws.message(audioFrame({ turn_id: "auto-next" }));
  const sent = ws.sent.length;
  core.cancel();
  core.cancel();
  assert.equal(items.length, 0);
  assert.equal(ws.sent.length, sent);
  emit("turn_start", { turn_id: "auto-next" });
  ws.message(audioFrame({ turn_id: "auto-next", chunk_seq: 1 }));
  emit("turn_end", { turn_id: "auto-next", total_chunks: 2 });
  emit("error", { turn_id: "auto-next", code: "TTS_FAILED", message: "late" });
  assert.equal(receiver.snapshot.state, "cancelled");
  assert.deepEqual(errors, []);
}));

for (const eof of [false, true]) {
  test(`speech interrupts automatic narration ${eof ? "after" : "before"} EOF and ignores its delayed output`, () => scenario(({ core, ws, emit, receiver, items, errors, transcripts }) => {
    emit("turn_start", { turn_id: "t1" });
    ws.message(audioFrame());
    if (eof) emit("turn_end", { turn_id: "t1", total_chunks: 1 });
    assert.equal(items.length, 1);
    const id = core.speechStart();
    assert.equal(items.length, 0);
    assert.equal(receiver.snapshot.state, "cancelled");
    emit("turn_start", { turn_id: "auto-delayed" });
    ws.message(audioFrame({ chunk_seq: 1 }));
    emit("turn_end", { turn_id: "t1", total_chunks: 2 });
    emit("turn_start", { turn_id: "question", client_utterance_id: id });
    core.speechEnd(segment());
    emit("turn_cancel", { turn_id: "t1", reason: "barge_in" });
    emit("transcript", { turn_id: "t1", text: "old" });
    emit("error", { turn_id: "t1", code: "TTS_FAILED", message: "old" });
    ws.message(audioFrame({ chunk_seq: 1 }));
    ws.message(audioFrame({ turn_id: "question" }));
    assert.equal(items.length, 1);
    assert.equal(receiver.snapshot.ref.turnId, "question");
    assert.deepEqual(errors, []);
    assert.deepEqual(transcripts, []);
  }));
}

test("Core can cancel automatic narration without an utterance and start another turn", () => scenario(({ core, ws, emit, receiver, items, errors }) => {
  emit("turn_start", { turn_id: "t1" });
  ws.message(audioFrame());
  emit("turn_cancel", { turn_id: "t1", reason: "barge_in" });
  assert.equal(receiver.snapshot.state, "cancelled");
  assert.equal(items.length, 0);
  assert.equal(core.ready, true);
  ws.message(audioFrame({ chunk_seq: 1 }));
  emit("turn_end", { turn_id: "t1", total_chunks: 2 });
  emit("turn_start", { turn_id: "auto-next", client_utterance_id: null });
  ws.message(audioFrame({ turn_id: "auto-next" }));
  assert.equal(items.length, 1);
  assert.equal(receiver.snapshot.ref.turnId, "auto-next");
  assert.deepEqual(errors, []);
  assert.deepEqual(ws.sent, []);
}));

test("turn errors stop automatic narration locally and allow the next question", () => scenario(({ core, ws, emit, receiver, items, errors }) => {
  emit("turn_start", { turn_id: "t1" });
  ws.message(audioFrame());
  emit("error", { turn_id: "t1", client_utterance_id: null, code: "TTS_FAILED", message: "provider failed" });
  assert.equal(items.length, 0);
  assert.equal(core.ready, true);
  assert.deepEqual(errors, ["TTS_FAILED: provider failed · 턴=t1"]);
  ws.message(audioFrame({ chunk_seq: 1 }));
  emit("turn_end", { turn_id: "t1", total_chunks: 2 });
  const id = core.speechStart();
  emit("turn_start", { turn_id: "question", client_utterance_id: id });
  core.speechEnd(segment());
  ws.message(audioFrame({ turn_id: "question" }));
  assert.equal(items.length, 1);
  assert.equal(receiver.snapshot.ref.turnId, "question");
  assert.equal(errors.length, 1);
}));

test("invalid automatic audio stops the turn without inventing an utterance or cancel event", () => scenario(({ core, ws, emit, receiver, items, errors }) => {
  emit("turn_start", { turn_id: "t1" });
  ws.message(audioFrame({ chunk_seq: 1 }));
  assert.equal(items.length, 0);
  assert.equal(receiver.snapshot.state, "cancelled");
  assert.equal(core.ready, true);
  assert.match(errors[0], /out_of_order/);
  assert.deepEqual(ws.sent, []);
  emit("turn_end", { turn_id: "t1", total_chunks: 2 });
  emit("turn_start", { turn_id: "auto-next" });
  ws.message(audioFrame({ turn_id: "auto-next" }));
  assert.equal(items.length, 1);
  assert.equal(errors.length, 1);
}));

test("misfire/cap sends no PCM, ignores delayed turn_start and resumes with a new utterance", () => scenario(({ core, ws, emit, receiver }) => {
  const old = core.speechStart();
  core.discardSpeech();
  core.discardSpeech();
  core.speechEnd(segment());
  assert.deepEqual(ws.sent.map(JSON.parse).map(event => event.type), ["speech_start", "speech_misfire"]);
  emit("turn_start", { turn_id: "old", client_utterance_id: old });
  assert.equal(receiver.snapshot.ref, null);
  const next = core.speechStart();
  assert.notEqual(old, next);
  emit("turn_start", { turn_id: "t1", client_utterance_id: next });
  core.speechEnd(segment());
  assert.equal(ws.sent.length, 5);
  assert.equal(receiver.snapshot.state, "receiving");
}));

test("barge-in stops locally before ack and stale audio/cancel/transcript/error cannot affect next turn", () => scenario(({ core, ws, emit, receiver, items, errors, transcripts }) => {
  const first = core.speechStart();
  emit("turn_start", { turn_id: "t1", client_utterance_id: first });
  core.speechEnd(segment());
  ws.message(audioFrame());
  assert.equal(items.length, 1);
  const second = core.speechStart();
  assert.equal(items.length, 0);
  ws.message(audioFrame({ chunk_seq: 1 }));
  emit("turn_start", { turn_id: "t2", client_utterance_id: second });
  emit("turn_cancel", { turn_id: "t1", reason: "barge_in" });
  emit("transcript", { turn_id: "t1", text: "old" });
  emit("error", { turn_id: "t1", client_utterance_id: first, code: "STT_FAILED", message: "old" });
  emit("turn_end", { turn_id: "t1", total_chunks: 2 });
  ws.message(audioFrame({ session_id: "other", turn_id: "t2" }));
  ws.message(audioFrame({ turn_id: "t2" }));
  assert.equal(items.length, 1);
  assert.equal(receiver.snapshot.ref.turnId, "t2");
  assert.deepEqual(errors, []);
  assert.deepEqual(transcripts, []);
}));

test("discarding input after submission preserves the response and queued audio in the same session", () => scenario(env => {
  const { core, ws, emit, receiver, items } = env;
  const id = core.speechStart();
  emit("turn_start", { turn_id: "t1", client_utterance_id: id });
  core.speechEnd(segment());
  ws.message(audioFrame());
  const sent = ws.sent.length;
  core.discardSpeech();
  assert.equal(ws.sent.length, sent);
  assert.equal(core.ready, true);
  assert.equal(items.length, 1);
  assert.equal(receiver.snapshot.state, "receiving");
  ws.message(audioFrame({ chunk_seq: 1 }));
  emit("turn_end", { turn_id: "t1", total_chunks: 2 });
  assert.equal(items.length, 2);
  assert.equal(receiver.snapshot.state, "draining");
  assert.equal(env.plays(), 2);
}));

test("VisitSession input recovery preserves Core output and accepts the next question in that session", () => scenario(async env => {
  const { core, ws, emit, items, sockets } = env;
  let input = null;
  const visit = new VisitSession(core, {
    async start() { input = { stream: {}, audioContext: {} }; },
    getInput: () => input,
    async stop() { input = null; },
  }, { async start() {}, async stop() {} }, () => {});
  const tick = () => new Promise(setImmediate);
  try {
    visit.start("ws://local/ws/session");
    await tick();
    assert.equal(visit.state, "ready");
    const id = core.speechStart();
    emit("turn_start", { turn_id: "t1", client_utterance_id: id });
    core.speechEnd(segment());
    ws.message(audioFrame());
    const sent = ws.sent.length;
    visit.observeVadState("error", "추론 실패");
    await tick();
    assert.equal(visit.state, "input-error");
    assert.equal(core.ready, true);
    assert.equal(ws.sent.length, sent);
    assert.equal(items.length, 1);
    ws.message(audioFrame({ chunk_seq: 1 }));
    visit.retryInput();
    await tick();
    assert.equal(visit.state, "ready");
    assert.equal(items.length, 2);
    assert.equal(sockets.length, 1);
    const next = core.speechStart();
    assert.notEqual(next, id);
    assert.equal(items.length, 0);
    emit("turn_start", { turn_id: "t2", client_utterance_id: next });
    core.speechEnd(segment());
    ws.message(audioFrame({ turn_id: "t2" }));
    assert.equal(items.length, 1);
    assert.equal(env.receiver.snapshot.ref.sessionId, "s1");
    assert.equal(env.receiver.snapshot.ref.turnId, "t2");
    const unfinished = core.speechStart();
    emit("turn_start", { turn_id: "t3", client_utterance_id: unfinished });
    visit.observeMicrophoneState("error", "입력 장치 중단");
    await tick();
    assert.equal(visit.state, "input-error");
    assert.deepEqual(JSON.parse(ws.sent.at(-1)), { type: "speech_misfire", client_utterance_id: unfinished });
    ws.message(audioFrame({ turn_id: "t3" }));
    assert.equal(items.length, 0);
    assert.equal(core.ready, true);
    assert.equal(sockets.length, 1);
  } finally {
    visit.stop();
    await tick();
  }
}));

test("empty transcript ends without audio; output count mismatch reports an error", () => scenario(({ core, emit, receiver, errors }) => {
  const id = core.speechStart();
  emit("turn_start", { turn_id: "t1", client_utterance_id: id });
  emit("turn_end", { turn_id: "t1", total_chunks: 0 });
  assert.equal(receiver.snapshot.state, "completed");
  const next = core.speechStart();
  emit("turn_start", { turn_id: "t2", client_utterance_id: next });
  emit("turn_end", { turn_id: "t2", total_chunks: 1 });
  assert.equal(receiver.snapshot.state, "error");
  assert.equal(errors.length, 1);
}));

test("invalid input cancels only that utterance; malformed messages disconnect and old callbacks stay inert", () => scenario(({ core, ws, sockets, emit, errors }) => {
  core.speechStart();
  core.speechEnd(segment(new Float32Array(240001)));
  assert.equal(ws.sent.length, 2);
  assert.equal(JSON.parse(ws.sent[1]).type, "speech_misfire");
  assert.equal(core.ready, true);
  const id = core.speechStart();
  emit("turn_start", { turn_id: "t1", client_utterance_id: id });
  ws.message("{broken");
  assert.equal(core.ready, false);
  core.connect("ws://local/ws/session");
  sockets[1].message({ type: "session.created", session_id: "s2" });
  ws.message({ type: "session.created", session_id: "old" });
  assert.equal(core.ready, true);
  assert.equal(errors.length, 2);
}));

test("send failures and disconnect release current input and playback without throwing", () => scenario(({ core, ws, states }) => {
  core.speechStart();
  ws.failSend = true;
  assert.doesNotThrow(() => core.speechEnd(segment()));
  assert.equal(core.ready, false);
  assert.equal(states.at(-1), "error");
}));
