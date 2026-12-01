import assert from "node:assert/strict";
import { test } from "node:test";
import vm from "node:vm";
import { createCoreSession, toArrayBuffer, SESSION_LIMITS } from "../core-session.js";
import { createCoreAudioOutput } from "../../audio-output-js/core-audio-output.js";
import { createButtonSpeechInput } from "../../audio-input-js/button-speech-input.js";
import { fakeContext, frame } from "../../audio-output-js/tests/fixtures.js";

const settle = () => new Promise(resolve => setImmediate(resolve));

function fakeSocket() {
  return {
    readyState: 1, bufferedAmount: 0, sent: [], closed: false,
    send(data) { this.sent.push(typeof data === "string" ? JSON.parse(data) : "pcm"); },
    close() { this.closed = true; this.readyState = 3; },
    emit(data) { this.onmessage?.({ data }); },
    event(seq, type, payload, sessionId = "s1") {
      this.emit(JSON.stringify({ event_id: `e${seq}`, seq, session_id: sessionId, type, ts: "0", payload }));
    },
  };
}

function fixture() {
  const sockets = [], errors = [], transcripts = [], timers = new Map();
  let nextTimer = 0, nextId = 0;
  const context = fakeContext();
  let session;
  const output = createCoreAudioOutput({ createContext: () => context, sendEvent: (event, ref) => session.sendEvent(event, ref) });
  session = createCoreSession({
    url: "ws://pc:8080/ws/session", output,
    createSocket: url => { const socket = fakeSocket(); socket.url = url; sockets.push(socket); return socket; },
    onError: message => errors.push(message), onTranscript: text => transcripts.push(text),
    setTimer(fn, ms) { timers.set(++nextTimer, { fn, ms }); return nextTimer; },
    clearTimer(timerId) { timers.delete(timerId); },
  });
  const recorder = {
    onFrameRecorded(fn) { this.frame = fn; }, onStop(fn) { this.stopped = fn; },
    onError(fn) { this.error = fn; }, onInterruptionBegin(fn) { this.interrupted = fn; },
    async start() {}, async stop() { this.stopped(); },
  };
  const input = createButtonSpeechInput({
    recorder, getConnection: session.getConnection, stopPlayback: session.beginUtterance,
    createUtteranceId: () => `u${++nextId}`, onChange: state => session.observeInput(state),
    setTimer: () => 0, clearTimer: () => {},
  });
  session.attachInput(input);
  const runTimers = ms => { for (const [key, timer] of [...timers]) if (timer.ms === ms) { timers.delete(key); timer.fn(); } };
  const open = () => {
    session.connect();
    const socket = sockets.at(-1);
    socket.emit(JSON.stringify({ type: "session.created", session_id: "s1", capabilities: {} }));
    return socket;
  };
  const pcm = () => recorder.frame({ frameBuffer: new Uint8Array([1, 2, 3, 4]).buffer });
  async function ask() {
    await input.start();
    pcm();
    input.submit();
    await settle();
  }
  return { session, output, input, context, sockets, errors, transcripts, timers, runTimers, open, ask, pcm };
}
const types = socket => socket.sent.map(m => m === "pcm" ? m : m.type);
const turn = (utterance, turnId = "t1") => ({ turn_id: turnId, client_utterance_id: utterance });

test("exposes the connection only after session.created and hands the session to output", () => {
  const f = fixture();
  f.session.connect();
  assert.equal(f.sockets[0].binaryType, "arraybuffer");
  assert.equal(f.session.getConnection(), null);
  assert.equal(f.session.snapshot().state, "connecting");
  f.sockets[0].emit(JSON.stringify({ type: "session.created", session_id: "s1", capabilities: { candidate_input: true } }));
  assert.deepEqual(f.session.getConnection(), { socket: f.sockets[0], sessionId: "s1" });
  assert.equal(f.output.snapshot().sessionId, "s1");
  assert.equal(f.session.snapshot().capabilities.candidate_input, true);
  assert.equal(f.session.connect(), false);
  assert.equal(f.timers.size, 0);
});

test("question round trip: tap input, matching turn plays, one playback_end after real ended", async () => {
  const f = fixture(), socket = f.open();
  await f.ask();
  assert.deepEqual(types(socket), ["speech_start", "pcm", "speech_end"]);
  socket.event(1, "turn_start", turn("u1"));
  assert.equal(f.output.snapshot().state, "receiving");
  socket.event(2, "transcript", { turn_id: "t1", text: "누가 그렸어?" });
  for (let i = 0; i < 2; i++) socket.emit(frame(i));
  socket.event(3, "turn_end", { turn_id: "t1", total_chunks: 2 });
  assert.deepEqual(f.transcripts, ["누가 그렸어?"]);
  f.context.sources.forEach(source => source.end());
  assert.deepEqual(socket.sent.at(-1), { type: "playback_end", turn_id: "t1" });
  assert.equal(f.session.snapshot().utterance, null);
});

test("ignores other sessions, replayed seq and turns for an older or discarded question", async () => {
  const f = fixture(), socket = f.open();
  await f.ask();
  socket.event(1, "turn_start", turn("u1"), "other");
  socket.event(1, "turn_start", turn("old"));
  assert.equal(f.output.snapshot().state, "idle");
  socket.event(1, "turn_start", turn("u1"));
  assert.equal(f.output.snapshot().state, "idle", "seq 1 was already consumed");
  await f.input.start();
  f.input.cancel();
  await settle();
  assert.equal(f.session.snapshot().utterance.state, "discarded");
  assert.equal(types(socket).at(-1), "speech_misfire");
  socket.event(2, "turn_start", turn("u2"));
  assert.equal(f.output.snapshot().state, "idle");
});

test("auto commentary waits for the question to finish and replaces nothing while it is open", async () => {
  const f = fixture(), socket = f.open();
  socket.event(1, "turn_start", turn(null, "a1"));
  assert.equal(f.output.snapshot().ref.turnId, "a1");
  await f.input.start();
  assert.equal(f.output.snapshot().state, "cancelled", "question tap stops commentary locally");
  socket.event(2, "turn_start", turn(null, "a2"));
  assert.equal(f.output.snapshot().ref.turnId, "a1", "recording question blocks commentary");
  f.pcm();
  f.input.submit();
  await settle();
  socket.event(3, "turn_start", turn(null, "a3"));
  assert.equal(f.output.snapshot().ref.turnId, "a1", "submitted question blocks commentary");
  socket.event(4, "turn_start", turn("u1", "t1"));
  socket.event(5, "turn_end", { turn_id: "t1", total_chunks: 0 });
  socket.event(6, "turn_start", turn(null, "a4"));
  assert.equal(f.output.snapshot().ref.turnId, "a4");
  assert.equal(types(socket).includes("playback_abort"), false);
});

test("barge-in drops the old turn's audio and late cancel without playback_abort", async () => {
  const f = fixture(), socket = f.open();
  socket.event(1, "turn_start", turn(null, "a1"));
  socket.emit(frame(0, { turn_id: "a1" }));
  await f.input.start();
  socket.emit(frame(1, { turn_id: "a1" }));
  socket.event(2, "turn_cancel", { turn_id: "a1", reason: "barge_in" });
  assert.equal(f.output.snapshot().receivedCount, 1);
  assert.deepEqual(types(socket), ["speech_start"]);
  assert.equal(f.session.snapshot().utterance.state, "recording", "late cancel of the old turn keeps the question");
});

test("turn_cancel of the current turn stops output silently and reopens auto commentary", async () => {
  const f = fixture(), socket = f.open();
  await f.ask();
  socket.event(1, "turn_start", turn("u1"));
  socket.emit(frame(0));
  socket.event(2, "turn_cancel", { turn_id: "t1", reason: "artwork_changed" });
  assert.equal(f.output.snapshot().state, "cancelled");
  socket.emit(frame(1));
  socket.event(3, "transcript", { turn_id: "t1", text: "late" });
  assert.deepEqual(f.transcripts, []);
  socket.event(4, "turn_start", turn(null, "a1"));
  assert.equal(f.output.snapshot().ref.turnId, "a1");
  assert.equal(types(socket).includes("playback_abort"), false);
});

test("turn_end after a user stop or local playback failure is expected and reports nothing more", () => {
  for (const local of ["stop", "corrupt"]) {
    const f = fixture(), socket = f.open();
    socket.event(1, "turn_start", turn(null, "a1"));
    socket.emit(frame(0, { turn_id: "a1" }));
    if (local === "stop") f.output.stopByUser();
    else { const bad = frame(1, { turn_id: "a1" }); new Uint8Array(bad)[4] = 0xff; socket.emit(bad); }
    socket.emit(frame(2, { turn_id: "a1" }));
    socket.event(2, "turn_end", { turn_id: "a1", total_chunks: 3 });
    assert.deepEqual(f.errors, []);
    assert.deepEqual(socket.sent.filter(m => m.type === "playback_abort").map(m => m.outcome), [local === "stop" ? "stopped" : "error"]);
    assert.equal(f.session.snapshot().state, "ready");
  }
});

test("Core errors stop only the matching question or turn; stale errors are ignored", async () => {
  const f = fixture(), socket = f.open();
  await f.ask();
  socket.event(1, "error", { client_utterance_id: "old", code: "STT", message: "x" });
  assert.deepEqual(f.errors, []);
  socket.event(2, "error", { client_utterance_id: "u1", code: "STT_EMPTY", message: "no speech" });
  assert.deepEqual(f.errors, ["STT_EMPTY: no speech"]);
  assert.equal(f.session.snapshot().utterance.state, "discarded");
  assert.equal(f.session.snapshot().state, "ready", "a turn error keeps the connection");
});

test("protocol violations close the connection, cancel input without sending, and allow reconnect", async () => {
  for (const bad of [
    socket => socket.event(-1, "turn_start", turn(null)),
    socket => socket.emit("x".repeat(SESSION_LIMITS.eventChars + 1)),
    socket => socket.event(1, "artwork_update", {}),
    socket => socket.emit(JSON.stringify({ type: "error" })),
    socket => socket.emit({ size: 3 }),
    socket => socket.emit("[]"),
  ]) {
    const f = fixture(), socket = f.open();
    await f.input.start();
    bad(socket);
    assert.equal(f.session.snapshot().state, "error");
    assert.equal(f.errors.length, 1);
    assert.equal(socket.closed, true);
    assert.equal(f.session.getConnection(), null);
    assert.equal(f.output.snapshot().sessionId, null);
    assert.deepEqual(types(socket), ["speech_start"], "no misfire on a closed connection");
    await settle();
    assert.equal(f.input.snapshot().state, "idle");
    f.open();
    assert.equal(f.session.snapshot().state, "ready");
  }
});

test("close, error and missing session.created within 15 s fail once", () => {
  const f = fixture();
  f.session.connect();
  f.runTimers(15000);
  assert.deepEqual(f.errors, ["Core session timed out"]);
  const socket = f.open();
  socket.onclose();
  socket.onerror?.();
  assert.equal(f.errors.length, 2);
  assert.equal(f.session.snapshot().error, "Core connection closed");
});

test("a failed playback report replaces the connection instead of retrying", async () => {
  const f = fixture(), socket = f.open();
  socket.event(1, "turn_start", turn(null, "a1"));
  socket.emit(frame(0, { turn_id: "a1" }));
  socket.event(2, "turn_end", { turn_id: "a1", total_chunks: 1 });
  socket.send = () => { throw new Error("closed"); };
  f.context.sources[0].end();
  assert.equal(f.output.snapshot().notificationError !== null, true);
  f.runTimers(0);
  assert.equal(f.session.snapshot().state, "error");
  assert.throws(() => f.session.sendEvent({ type: "playback_end", turn_id: "a1" }, f.output.snapshot().ref ?? { sessionId: "s1" }));
});

test("a full or invalid send backlog closes the session and permits playback after reconnecting", () => {
  for (const pending of [SESSION_LIMITS.sendBacklogBytes + 1, Number.NaN, -1]) {
    const f = fixture(), socket = f.open();
    socket.event(1, "turn_start", turn(null, "a1"));
    socket.emit(frame(0, { turn_id: "a1" }));
    socket.event(2, "turn_end", { turn_id: "a1", total_chunks: 1 });
    socket.bufferedAmount = pending;
    f.context.sources[0].end();
    assert.ok(f.output.snapshot().notificationError);
    assert.deepEqual(socket.sent, [], "the rejected report is not sent or retried");
    f.runTimers(0);
    assert.equal(f.session.snapshot().state, "error");
    assert.equal(f.session.getConnection(), null);
    assert.equal(socket.closed, true);

    const next = f.open();
    next.event(1, "turn_start", turn(null, "a2"));
    next.event(2, "turn_end", { turn_id: "a2", total_chunks: 0 });
    assert.deepEqual(next.sent, [{ type: "playback_end", turn_id: "a2" }]);
  }
});

test("sendEvent refuses other sessions, accepts the backlog limit and missing bufferedAmount", () => {
  const f = fixture(), socket = f.open(), ref = { sessionId: "s1", turnId: "t1" };
  assert.throws(() => f.session.sendEvent({ type: "x" }, { sessionId: "s2" }));
  socket.bufferedAmount = SESSION_LIMITS.sendBacklogBytes;
  assert.equal(f.session.sendEvent({ type: "x" }, ref), true);
  delete socket.bufferedAmount;
  assert.equal(f.session.sendEvent({ type: "x" }, ref), true);
});

test("binary frames are normalized from views and other realms; non-buffers are rejected", () => {
  const raw = frame(0), view = new Uint8Array(raw.byteLength + 2);
  view.set(new Uint8Array(raw), 1);
  assert.deepEqual(new Uint8Array(toArrayBuffer(view.subarray(1, raw.byteLength + 1))), new Uint8Array(raw));
  const foreign = vm.runInNewContext("new ArrayBuffer(4)");
  assert.equal(foreign instanceof ArrayBuffer, false);
  assert.equal(toArrayBuffer(foreign) instanceof ArrayBuffer, true);
  assert.equal(toArrayBuffer({ byteLength: 4 }), null);
});

test("disconnect and dispose cancel recording and block reconnection after dispose", async () => {
  const f = fixture(), socket = f.open();
  await f.input.start();
  f.session.disconnect();
  await settle();
  assert.equal(f.session.snapshot().state, "idle");
  assert.equal(f.input.snapshot().outcome, "discarded");
  assert.deepEqual(types(socket), ["speech_start"]);
  f.session.dispose();
  assert.equal(f.session.connect(), false);
  assert.equal(f.session.snapshot().state, "disposed");
});

test("closing on a host that rejects null socket handlers still cleans input and output", async () => {
  const sockets = [];
  const context = fakeContext();
  let session;
  const output = createCoreAudioOutput({ createContext: () => context, sendEvent: (event, ref) => session.sendEvent(event, ref) });
  session = createCoreSession({ url: "ws://pc/ws/session", output,
    createSocket: () => {
      const socket = fakeSocket();
      for (const name of ["onmessage", "onerror", "onclose"]) {
        let value;
        Object.defineProperty(socket, name, { get: () => value,
          set(next) { if (next == null) throw new TypeError("host rejects null"); value = next; } });
      }
      sockets.push(socket); return socket;
    },
    setTimer: () => 1, clearTimer: () => {},
  });
  let inputDisconnected = false;
  session.attachInput({ disconnect() { inputDisconnected = true; } });
  session.connect();
  sockets[0].emit(JSON.stringify({ type: "session.created", session_id: "s1", capabilities: {} }));
  sockets[0].event(0, "turn_start", { turn_id: "t1", trigger: "auto_commentary" });
  assert.equal(output.snapshot().state, "receiving");
  session.disconnect();
  assert.equal(sockets[0].closed, true);
  assert.equal(inputDisconnected, true);
  assert.equal(output.snapshot().state, "idle");
  assert.equal(session.snapshot().state, "idle");
  assert.equal(session.connect(), true);
});
