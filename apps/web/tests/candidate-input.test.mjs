import assert from "node:assert/strict";
import { test } from "node:test";
import { CandidateInput } from "../src/candidate-input.ts";
import { CoreAudioSocket } from "../src/playback/core-socket.ts";
import { AudioReceiver } from "../src/playback/receiver.ts";
import { SpeechInput } from "../src/playback/speech-input.ts";
import { encodeMonoWav } from "../src/vad/wav.ts";

function audioFrame(turnId = "t1") {
  const wav = encodeMonoWav(new ArrayBuffer(320), 16000);
  const header = new TextEncoder().encode(JSON.stringify({
    session_id: "s1", turn_id: turnId, chunk_seq: 0, mime_type: "audio/wav",
    sample_rate_hz: 16000, sample_count: 160, duration_ms: 10,
  }));
  const frame = new Uint8Array(4 + header.length + wav.byteLength);
  new DataView(frame.buffer).setUint32(0, header.length, false);
  frame.set(header, 4);
  frame.set(new Uint8Array(wav), 4 + header.length);
  return frame.buffer;
}

const segment = (audio = new Float32Array([0.5, -0.5, 0])) => ({ audio, sampleRate: 16000, durationMs: audio.length / 16 });

/** options.capabilities가 undefined면 기존 Core처럼 capabilities 없이 session.created를 보낸다. */
async function scenario(run, options = {}) {
  const capabilities = "capabilities" in options ? options.capabilities : { candidate_input: true };
  const original = Object.getOwnPropertyDescriptor(globalThis, "WebSocket");
  const sockets = [];
  class Socket {
    static OPEN = 1;
    readyState = 1;
    bufferedAmount = 0;
    sent = [];
    constructor() { sockets.push(this); }
    send(data) { this.sent.push(data); }
    close() { this.readyState = 3; this.onclose?.(); }
    message(data) { this.onmessage({ data: typeof data === "object" && !(data instanceof ArrayBuffer) ? JSON.stringify(data) : data }); }
  }
  Object.defineProperty(globalThis, "WebSocket", { configurable: true, value: Socket });
  const state = { paused: false, items: [] };
  const transcripts = [];
  const errors = [];
  const logs = [];
  const timers = [];
  const receiver = new AudioReceiver({
    enqueue(entries) { state.items.push(...entries); }, play() {},
    stop() { state.items.length = 0; state.paused = false; },
    pause() { state.paused = true; }, resume() { state.paused = false; },
  }, { onChange(snapshot) { core.observeReceiverState(snapshot); speech.observeReceiverState(snapshot); } });
  const core = new CoreAudioSocket(receiver, {
    onState() {}, onError: message => errors.push(message), onTranscript: text => transcripts.push(text),
    onLog: message => logs.push(message), onCandidateResult: result => candidates.handleResult(result),
  });
  const speech = new SpeechInput(core, receiver);
  const candidates = new CandidateInput(core, speech, receiver, {
    onLog: message => logs.push(message),
    setTimer: callback => { timers.push(callback); return timers.length - 1; },
    clearTimer: handle => { timers[handle] = null; },
  });
  core.connect("ws://local/ws/session");
  const ws = sockets[0];
  ws.message({ type: "session.created", session_id: "s1", ...(capabilities === undefined ? {} : { capabilities }) });
  let seq = 0;
  const emit = (type, payload) => ws.message({ type, payload, session_id: "s1", seq: seq++ });
  /** 전송한 JSON 이벤트 타입과 binary 표시를 순서대로. */
  const sentTypes = () => ws.sent.map(item => (typeof item === "string" ? JSON.parse(item).type : "<pcm>"));
  const sentEvents = () => ws.sent.filter(item => typeof item === "string").map(JSON.parse);
  const narrate = () => { emit("turn_start", { turn_id: "t1", artwork_id: "art-a" }); ws.message(audioFrame("t1")); };
  try {
    await run({ core, speech, candidates, receiver, ws, emit, state, transcripts, errors, logs, timers, sentTypes, sentEvents, narrate, sockets });
  } finally {
    core.dispose();
    if (original) Object.defineProperty(globalThis, "WebSocket", original);
    else delete globalThis.WebSocket;
  }
}

const candidateId = ({ sentEvents }) => sentEvents().find(event => event.type === "candidate_start").client_utterance_id;

test("without candidate_input the legacy interrupt path is kept", () => scenario(({ candidates, core, receiver, sentTypes, narrate, state }) => {
  assert.equal(core.candidateReady, false);
  narrate();
  candidates.start();
  assert.deepEqual(sentTypes(), ["speech_start"]);
  assert.equal(receiver.snapshot.state, "cancelled");
  assert.equal(state.paused, false);
  candidates.end(segment());
  assert.deepEqual(sentTypes(), ["speech_start", "<pcm>", "speech_end"]);
  assert.equal(candidates.pending, false);
}, { capabilities: undefined }));

test("candidate_input false or malformed capabilities keep the legacy path", async () => {
  for (const capabilities of [{ candidate_input: false }, { candidate_input: "true" }, [], null]) {
    await scenario(({ candidates, core, sentTypes, narrate }) => {
      assert.equal(core.candidateReady, false);
      narrate(); candidates.start();
      assert.deepEqual(sentTypes(), ["speech_start"]);
    }, { capabilities });
  }
});

test("with candidate_input but nothing playing, a spoken question uses the legacy path", () => scenario(({ candidates, core, sentTypes }) => {
  assert.equal(core.candidateReady, true);
  candidates.start();
  assert.deepEqual(sentTypes(), ["speech_start"]);
  candidates.end(segment());
  assert.deepEqual(sentTypes(), ["speech_start", "<pcm>", "speech_end"]);
  assert.equal(candidates.pending, false);
}));

test("confirmed speech holds the narration and sends candidate_start, PCM and candidate_end in order", () => scenario(env => {
  const { candidates, receiver, state, sentTypes, sentEvents, narrate } = env;
  narrate();
  candidates.start();
  assert.equal(state.paused, true);
  assert.equal(receiver.snapshot.state, "receiving");
  assert.deepEqual(sentTypes(), ["candidate_start"]);
  assert.equal(sentEvents()[0].held_turn_id, "t1");
  candidates.end(segment());
  assert.deepEqual(sentTypes(), ["candidate_start", "<pcm>", "candidate_end"]);
  const end = sentEvents()[1];
  assert.equal(end.client_utterance_id, candidateId(env));
  assert.equal(end.byte_length, 6);
  assert.equal(state.paused, true);
  assert.equal(receiver.snapshot.state, "receiving");
  assert.equal(candidates.pending, true);
}));

test("ignore resumes the narration without sending speech events", () => scenario(env => {
  const { candidates, state, ws, emit, sentTypes, narrate, receiver, speech } = env;
  narrate(); candidates.start(); candidates.end(segment());
  emit("candidate_result", { client_utterance_id: candidateId(env), held_turn_id: "t1", result: "ignore" });
  assert.equal(state.paused, false);
  assert.equal(receiver.snapshot.ref.turnId, "t1");
  assert.equal(speech.snapshot.state, "idle");
  assert.equal(candidates.pending, false);
  assert.deepEqual(sentTypes(), ["candidate_start", "<pcm>", "candidate_end"]);
  // 해설은 그대로 이어져 정상 완료를 알릴 수 있다.
  emit("turn_end", { turn_id: "t1", total_chunks: 1 });
  receiver.observePlaybackEvent("started", state.items[0]);
  receiver.observePlaybackEvent("ended", state.items[0]);
  assert.equal(JSON.parse(ws.sent.at(-1)).type, "playback_end");
}));

test("request never resends speech; Core's turn_cancel and turn_start play the new answer", () => scenario(env => {
  const { candidates, state, emit, ws, sentTypes, narrate, receiver, transcripts, speech, errors } = env;
  narrate(); candidates.start(); candidates.end(segment());
  const id = candidateId(env);
  emit("candidate_result", { client_utterance_id: id, held_turn_id: "t1", result: "request" });
  assert.equal(candidates.pending, false);
  assert.equal(state.paused, true, "Core의 turn_cancel 전에는 보류를 풀지 않는다");
  emit("turn_cancel", { turn_id: "t1", reason: "barge_in" });
  assert.equal(receiver.snapshot.state, "cancelled");
  assert.equal(speech.snapshot.state, "idle");
  emit("turn_start", { turn_id: "t2", trigger: "user_speech", client_utterance_id: id, artwork_id: "art-a" });
  assert.equal(receiver.snapshot.ref.turnId, "t2");
  assert.equal(receiver.snapshot.state, "receiving");
  assert.equal(state.paused, false);
  emit("transcript", { turn_id: "t2", text: "이 작품은 언제 그려졌나요?" });
  assert.deepEqual(transcripts, ["이 작품은 언제 그려졌나요?"]);
  ws.message(audioFrame("t2"));
  assert.equal(state.items.length, 1);
  assert.deepEqual(sentTypes(), ["candidate_start", "<pcm>", "candidate_end"], "speech_start·PCM 재전송 없음");
  assert.deepEqual(errors, []);
  emit("turn_end", { turn_id: "t2", total_chunks: 1 });
  receiver.observePlaybackEvent("started", state.items[0]);
  receiver.observePlaybackEvent("ended", state.items[0]);
  assert.deepEqual(ws.sent.filter(item => typeof item === "string").map(JSON.parse).at(-1), { type: "playback_end", turn_id: "t2" });
}));

test("request answer survives when the held turn already ended in Core (no turn_cancel)", () => scenario(env => {
  const { candidates, emit, narrate, receiver, transcripts } = env;
  narrate(); candidates.start(); candidates.end(segment());
  const id = candidateId(env);
  emit("turn_end", { turn_id: "t1", total_chunks: 1 });
  emit("candidate_result", { client_utterance_id: id, held_turn_id: "t1", result: "request" });
  emit("turn_start", { turn_id: "t2", trigger: "user_speech", client_utterance_id: id });
  emit("transcript", { turn_id: "t2", text: "다시 설명해 주세요" });
  assert.equal(receiver.snapshot.ref.turnId, "t2");
  assert.deepEqual(transcripts, ["다시 설명해 주세요"]);
}));

test("error and unknown results resume the narration", async () => {
  for (const [result, reason] of [
    ["error", "CANDIDATE_INVALIDATED"], ["error", "CANDIDATE_TOO_LONG"], ["error", "CANDIDATE_STT_TIMEOUT"],
    ["error", "INTERNAL_ERROR"], ["error", null], ["uncertain", "LOW_CONFIDENCE"],
  ]) {
    await scenario(env => {
      const { candidates, state, emit, narrate, receiver, errors, sentTypes } = env;
      narrate(); candidates.start(); candidates.end(segment());
      emit("candidate_result", { client_utterance_id: candidateId(env), result, ...(reason ? { reason } : {}) });
      assert.equal(state.paused, false, `${result}/${reason}`);
      assert.equal(receiver.snapshot.state, "receiving");
      assert.equal(receiver.snapshot.ref.turnId, "t1");
      assert.equal(candidates.pending, false);
      assert.deepEqual(errors, []);
      assert.deepEqual(sentTypes(), ["candidate_start", "<pcm>", "candidate_end"]);
    });
  }
});

test("a missing result times out, cancels the candidate and resumes", () => scenario(env => {
  const { candidates, state, timers, narrate, emit, sentEvents, transcripts } = env;
  narrate(); candidates.start();
  assert.equal(timers.length, 0, "발화 중에는 시간 제한을 걸지 않는다");
  candidates.end(segment());
  assert.equal(timers.length, 1);
  timers[0]();
  assert.equal(state.paused, false);
  assert.equal(candidates.pending, false);
  assert.deepEqual(sentEvents().at(-1), { type: "candidate_cancel", client_utterance_id: candidateId(env) });
  // 늦게 온 request는 버려 새 턴이 시작되지 않는다.
  emit("candidate_result", { client_utterance_id: candidateId(env), result: "request" });
  emit("turn_start", { turn_id: "t2", trigger: "user_speech", client_utterance_id: candidateId(env) });
  assert.equal(env.receiver.snapshot.ref.turnId, "t1");
  assert.deepEqual(transcripts, []);
}));

test("a result clears the timeout", () => scenario(env => {
  const { candidates, timers, narrate, emit } = env;
  narrate(); candidates.start(); candidates.end(segment());
  emit("candidate_result", { client_utterance_id: candidateId(env), result: "ignore" });
  assert.equal(timers[0], null);
}));

test("discarding the speech cancels the candidate and resumes", () => scenario(env => {
  const { candidates, state, narrate, sentEvents, sentTypes } = env;
  narrate(); candidates.start();
  candidates.discard();
  assert.equal(state.paused, false);
  assert.equal(candidates.pending, false);
  assert.deepEqual(sentTypes(), ["candidate_start", "candidate_cancel"]);
  assert.equal(sentEvents()[1].client_utterance_id, candidateId(env));
}));

test("changing the recognised artwork cancels the candidate and resumes; the first artwork does not", () => scenario(env => {
  const { candidates, state, narrate, sentTypes } = env;
  candidates.observeArtwork("art-a");
  narrate(); candidates.start(); candidates.end(segment());
  candidates.observeArtwork(null);
  candidates.observeArtwork("art-a");
  assert.equal(candidates.pending, true);
  candidates.observeArtwork("art-b");
  assert.equal(candidates.pending, false);
  assert.equal(state.paused, false);
  assert.deepEqual(sentTypes(), ["candidate_start", "<pcm>", "candidate_end", "candidate_cancel"]);
}));

test("an artwork change that Core reports as CANDIDATE_INVALIDATED is not an error", () => scenario(env => {
  const { candidates, state, narrate, emit, errors } = env;
  narrate(); candidates.start(); candidates.end(segment());
  emit("turn_cancel", { turn_id: "t1", reason: "artwork_changed" });
  emit("candidate_result", { client_utterance_id: candidateId(env), result: "error", reason: "CANDIDATE_INVALIDATED" });
  assert.equal(candidates.pending, false);
  assert.equal(state.paused, false);
  assert.deepEqual(errors, []);
}));

test("disconnect clears the candidate and later results are ignored", () => scenario(env => {
  const { candidates, core, narrate, ws, sockets, state } = env;
  narrate(); candidates.start(); candidates.end(segment());
  candidates.cancel("Core 연결 변경");
  core.disconnect();
  assert.equal(candidates.pending, false);
  assert.equal(core.candidateReady, false);
  assert.equal(state.items.length, 0);
  assert.equal(sockets.length, 1);
  assert.equal(ws.readyState, 3);
  candidates.handleResult({ candidateId: "x", decision: "request", reason: null });
}));

test("a new speech replaces the pending candidate", () => scenario(env => {
  const { candidates, narrate, emit, sentEvents, sentTypes, state } = env;
  narrate(); candidates.start(); candidates.end(segment());
  const first = candidateId(env);
  candidates.start();
  const types = sentTypes();
  assert.deepEqual(types.slice(-2), ["candidate_cancel", "candidate_start"]);
  const second = sentEvents().filter(event => event.type === "candidate_start").at(-1).client_utterance_id;
  assert.notEqual(first, second);
  emit("candidate_result", { client_utterance_id: first, result: "ignore" });
  assert.equal(state.paused, true, "이전 후보의 늦은 결과가 새 보류를 풀면 안 된다");
  candidates.end(segment());
  emit("candidate_result", { client_utterance_id: second, result: "ignore" });
  assert.equal(state.paused, false);
}));

test("a legacy speech_start cancels a stale candidate", () => scenario(env => {
  const { candidates, core, narrate, sentEvents, emit } = env;
  narrate(); candidates.start(); candidates.end(segment());
  const id = candidateId(env);
  core.speechStart();
  assert.equal(sentEvents().at(-2).type, "candidate_cancel");
  assert.equal(sentEvents().at(-1).type, "speech_start");
  emit("candidate_result", { client_utterance_id: id, result: "request" });
  assert.equal(candidates.pending, true, "CandidateInput은 Core 결과가 아니라 취소 호출로만 정리된다");
}));

test("malformed candidate_result is rejected like other malformed Core events", () => scenario(env => {
  const { candidates, narrate, emit, errors } = env;
  narrate(); candidates.start(); candidates.end(segment());
  emit("candidate_result", { client_utterance_id: candidateId(env), result: "maybe" });
  assert.equal(errors.length, 1);
}));

const earlyStt = { capabilities: { candidate_input: true, early_stt: true } };
const utterance = (samples) => new Float32Array(samples).map((_, index) => ((index % 200) - 100) / 200);

test("early_stt: a draft sends the PCM so far, and an unresumed end closes with the draft length and no more PCM", () => scenario(env => {
  const { candidates, core, ws, sentTypes, sentEvents, narrate, logs } = env;
  assert.equal(core.earlySttReady, true);
  narrate();
  candidates.start();
  const audio = utterance(4000);
  candidates.draft(audio.subarray(0, 3000));
  assert.deepEqual(sentTypes(), ["candidate_start", "<pcm>", "candidate_draft"]);
  const draft = sentEvents()[1];
  assert.equal(draft.client_utterance_id, candidateId(env));
  assert.equal(draft.byte_length, 6000);
  assert.ok(ws.sent[1] instanceof ArrayBuffer);
  assert.equal(ws.sent[1].byteLength, 6000);
  // 같은 후보의 두 번째 draft는 보내지 않는다.
  candidates.draft(audio.subarray(0, 3500));
  assert.equal(sentTypes().length, 3);
  candidates.end(segment(audio));
  assert.deepEqual(sentTypes(), ["candidate_start", "<pcm>", "candidate_draft", "candidate_end"]);
  assert.equal(sentEvents()[2].byte_length, 6000);
  assert.equal(candidates.pending, true);
  assert.ok(logs.some(message => message.startsWith("STT 미리 시작 · 188ms")));
}, earlyStt));

test("early_stt: speaking again after a draft sends only the remaining PCM and closes with the full length", () => scenario(env => {
  const { candidates, ws, sentTypes, sentEvents, narrate } = env;
  narrate();
  candidates.start();
  const audio = utterance(4000);
  candidates.draft(audio.subarray(0, 3000));
  candidates.resume();
  candidates.end(segment(audio));
  assert.deepEqual(sentTypes(), ["candidate_start", "<pcm>", "candidate_draft", "<pcm>", "candidate_end"]);
  assert.ok(ws.sent[3] instanceof ArrayBuffer);
  assert.equal(ws.sent[1].byteLength + ws.sent[3].byteLength, 8000);
  assert.equal(sentEvents()[2].byte_length, 8000);
}, earlyStt));

test("without early_stt a draft is never sent and the end sends the whole PCM as before", async () => {
  for (const capabilities of [{ candidate_input: true }, { candidate_input: true, early_stt: "true" }, { candidate_input: false, early_stt: true }]) {
    await scenario(({ candidates, core, sentTypes, narrate }) => {
      assert.equal(core.earlySttReady, false);
      narrate();
      candidates.start();
      candidates.draft(utterance(3000));
      candidates.resume();
      candidates.end(segment(utterance(4000)));
      assert.deepEqual(sentTypes(), capabilities.candidate_input
        ? ["candidate_start", "<pcm>", "candidate_end"]
        : ["speech_start", "<pcm>", "speech_end"]);
    }, { capabilities });
  }
});

test("early_stt: no draft without a recording candidate or on the legacy question path", () => scenario(env => {
  const { candidates, sentTypes } = env;
  candidates.draft(utterance(3000)); // 후보 없음
  candidates.start(); // 재생 중인 해설이 없어 기존 질문 경로
  candidates.draft(utterance(3000));
  candidates.end(segment(utterance(4000)));
  assert.deepEqual(sentTypes(), ["speech_start", "<pcm>", "speech_end"]);
}, earlyStt));

test("early_stt: no draft after the candidate has ended", () => scenario(env => {
  const { candidates, sentTypes, narrate } = env;
  narrate();
  candidates.start();
  candidates.end(segment(utterance(4000)));
  candidates.draft(utterance(3000));
  candidates.resume();
  assert.deepEqual(sentTypes(), ["candidate_start", "<pcm>", "candidate_end"]);
}, earlyStt));

test("early_stt: a draft that is not the prefix of the final audio cancels the candidate and resumes the narration", () => scenario(env => {
  const { candidates, sentTypes, narrate, errors, state } = env;
  narrate();
  candidates.start();
  candidates.draft(utterance(3000).map(value => -value));
  candidates.end(segment(utterance(4000)));
  assert.deepEqual(sentTypes(), ["candidate_start", "<pcm>", "candidate_draft", "candidate_cancel"]);
  assert.equal(candidates.pending, false);
  assert.equal(state.paused, false);
  assert.ok(errors.some(message => message.includes("일치하지 않습니다")));
}, earlyStt));

test("candidate_result logs STT wait timings when Core sends them", () => scenario(env => {
  const { candidates, emit, narrate, logs } = env;
  narrate();
  candidates.start();
  candidates.draft(utterance(3000));
  candidates.end(segment(utterance(3000)));
  emit("candidate_result", {
    client_utterance_id: candidateId(env), held_turn_id: "t1", result: "ignore",
    timings: { stt_ms: 900.5, stt_wait_ms: 120.2, stt_drafts: 1, stt_drafts_wasted: 0, server_elapsed_ms: 130 },
  });
  assert.ok(logs.some(message => message.includes("ignore · stt_ms=900.5 stt_wait_ms=120.2 stt_drafts=1 stt_drafts_wasted=0 draft 전송")));
}, earlyStt));

test("early_stt: the visit toggle turned off sends no draft and the whole PCM, like Core without early_stt", () => scenario(env => {
  const { candidates, core, sentTypes, narrate, emit } = env;
  assert.equal(core.earlySttReady, true);
  candidates.earlySttEnabled = false;
  narrate();
  candidates.start();
  candidates.draft(utterance(3000));
  candidates.resume();
  candidates.end(segment(utterance(4000)));
  assert.deepEqual(sentTypes(), ["candidate_start", "<pcm>", "candidate_end"]);
  emit("candidate_result", { client_utterance_id: candidateId(env), held_turn_id: "t1", result: "ignore" });

  // 다시 켜면 다음 후보부터 미리 보낸다.
  candidates.earlySttEnabled = true;
  narrate();
  candidates.start();
  candidates.draft(utterance(3000));
  assert.deepEqual(sentTypes().slice(3), ["candidate_start", "<pcm>", "candidate_draft"]);
}, earlyStt));
