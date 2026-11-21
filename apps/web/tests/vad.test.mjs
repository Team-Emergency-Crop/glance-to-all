import assert from "node:assert/strict";
import { test } from "node:test";
import { VadSession } from "../src/vad/vad.ts";

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}

function input() {
  const track = { readyState: "live", muted: false };
  return {
    stream: { getAudioTracks: () => [track] },
    audioContext: { state: "running" },
  };
}

function engine(start = async () => {}) {
  return {
    starts: 0, disposals: 0, resets: 0,
    async start() { this.starts++; await start(); },
    reset() { this.resets++; },
    async dispose() { this.disposals = 1; },
  };
}

function harness(factory, callbacks = {}) {
  const states = [];
  const segments = [];
  const errors = [];
  const probabilities = [];
  let speechStarts = 0;
  let confirmedStarts = 0;
  let misfires = 0;
  let discards = 0;
  const session = new VadSession({
    onState: (state) => states.push(state),
    onProbability: (value) => probabilities.push(value),
    onSpeechStart: () => { speechStarts++; },
    onSpeechRealStart: () => { confirmedStarts++; },
    onSpeechEnd: (segment) => segments.push(segment),
    onVADMisfire: () => { misfires++; },
    onSpeechDiscarded: () => { discards++; },
    onError: (message) => errors.push(message),
    onLog() {},
    ...callbacks,
  }, factory);
  return { session, states, segments, errors, probabilities, starts: () => speechStarts, confirmed: () => confirmedStarts, misfires: () => misfires, discards: () => discards };
}

test("passes the existing stream/context and delivers 16kHz speech metadata", async () => {
  const source = input();
  let options;
  const detector = engine(async () => {
    assert.equal(await options.getStream(), source.stream);
    assert.equal(options.audioContext, source.audioContext);
  });
  const env = harness(async (settings) => { options = settings; return detector; });
  await env.session.start(source);
  assert.deepEqual(env.states, ["loading", "listening"]);
  options.onSpeechStart();
  options.onSpeechRealStart();
  const audio = new Float32Array(16000);
  options.onSpeechEnd(audio);
  assert.equal(env.starts(), 1);
  assert.equal(env.confirmed(), 1);
  assert.equal(env.segments.length, 1);
  assert.equal(env.segments[0].audio, audio);
  assert.equal(env.segments[0].sampleRate, 16000);
  assert.equal(env.segments[0].durationMs, 1000);
  await env.session.stop();
  assert.equal(detector.disposals, 1);
});

test("standalone end-wait overrides apply per start without changing the shared default", async () => {
  const waits = [];
  const env = harness(async settings => { waits.push(settings.redemptionMs); return engine(); });
  for (const wait of [700, 1000, 1400]) {
    await env.session.start(input(), wait);
    await env.session.stop();
  }
  await env.session.start(input()); await env.session.stop();
  assert.deepEqual(waits, [700, 1000, 1400, 1400]);
  for (const wait of [-1, NaN, Infinity, 15001]) await assert.rejects(env.session.start(input(), wait), /말끝 대기/);
  assert.equal(waits.length, 4);
});

test("standalone minimum speech applies per start and rejects settings shorter than one V5 frame", async () => {
  const minimums = [];
  const env = harness(async settings => { minimums.push(settings.minSpeechMs); return engine(); });
  for (const minimum of [100, 200, 400]) {
    await env.session.start(input(), 700, minimum);
    await env.session.stop();
  }
  await env.session.start(input()); await env.session.stop();
  assert.deepEqual(minimums, [100, 200, 400, 400]);
  for (const minimum of [-1, 0, 31, NaN, Infinity, 15001]) {
    await assert.rejects(env.session.start(input(), 700, minimum), /최소 발화/);
  }
  assert.equal(minimums.length, 4);
});

test("standalone thresholds apply per start without changing the shared default", async () => {
  const thresholds = [];
  const env = harness(async settings => {
    thresholds.push([settings.positiveSpeechThreshold, settings.negativeSpeechThreshold]);
    return engine();
  });
  await env.session.start(input(), 1400, 400, { positive: 0.5, negative: 0.35 });
  await env.session.stop();
  await env.session.start(input()); await env.session.stop();
  assert.deepEqual(thresholds, [[0.5, 0.35], [0.3, 0.25]]);
  for (const [positive, negative] of [[0.3, 0.4], [0, 0], [1, 0.5], [0.5, 0], [NaN, 0.3]]) {
    await assert.rejects(env.session.start(input(), 1400, 400, { positive, negative }), /임계값/);
  }
  assert.equal(thresholds.length, 2);
});

test("misfires and stopped partial speech do not produce completed segments", async () => {
  let options;
  const env = harness(async (settings) => { options = settings; return engine(); });
  await env.session.start(input());
  options.onSpeechStart();
  options.onVADMisfire();
  options.onSpeechRealStart();
  options.onSpeechStart();
  await env.session.stop();
  options.onSpeechRealStart();
  options.onSpeechEnd(new Float32Array(16000));
  assert.equal(env.misfires(), 1);
  assert.equal(env.confirmed(), 0);
  assert.equal(env.segments.length, 0);
  assert.equal(env.states.at(-1), "idle");
});

test("stopping model loading disposes the late engine without starting it", async () => {
  const loading = deferred();
  let options;
  const detector = engine();
  const env = harness(async (settings) => { options = settings; return loading.promise; });
  const starting = env.session.start(input());
  options.onSpeechStart();
  assert.equal(env.starts(), 0);
  await env.session.stop();
  loading.resolve(detector);
  await starting;
  assert.equal(detector.starts, 0);
  assert.equal(detector.disposals, 1);
  options.onSpeechEnd(new Float32Array(16000));
  assert.equal(env.segments.length, 0);
  assert.equal(env.states.at(-1), "idle");
});

test("a canceled loading result cannot replace a newer detector", async () => {
  const loading = deferred();
  const detectors = [engine(), engine()];
  const settings = [];
  const env = harness(async (options) => {
    settings.push(options);
    return settings.length === 1 ? loading.promise : detectors[1];
  });
  const oldStart = env.session.start(input());
  await env.session.stop();
  await env.session.start(input());
  loading.resolve(detectors[0]);
  await oldStart;
  settings[0].onSpeechStart();
  settings[0].onSpeechRealStart();
  settings[0].onSpeechEnd(new Float32Array(16000));
  settings[1].onSpeechStart();
  settings[1].onSpeechRealStart();
  settings[1].onSpeechEnd(new Float32Array(32000));
  assert.equal(env.starts(), 1);
  assert.equal(env.confirmed(), 1);
  assert.equal(env.segments.length, 1);
  assert.equal(env.segments[0].durationMs, 2000);
  assert.equal(detectors[0].starts, 0);
  assert.equal(detectors[1].disposals, 0);
  await env.session.dispose();
});

test("stopping during audio initialization prevents late state changes", async () => {
  const initializing = deferred();
  const detector = engine(() => initializing.promise);
  const env = harness(async () => detector);
  const starting = env.session.start(input());
  await new Promise(setImmediate);
  await env.session.stop();
  const stateCount = env.states.length;
  initializing.resolve();
  await starting;
  assert.equal(env.states.length, stateCount);
  assert.equal(env.states.at(-1), "idle");
  assert.equal(detector.disposals, 1);
});

test("late load failure does not overwrite a restarted session", async () => {
  const loading = deferred();
  let calls = 0;
  const env = harness(async () => ++calls === 1 ? loading.promise : engine());
  const oldStart = env.session.start(input());
  await env.session.stop();
  await env.session.start(input());
  loading.reject(new Error("old load failure"));
  await oldStart;
  assert.equal(env.states.at(-1), "listening");
  assert.equal(env.errors.length, 0);
  await env.session.dispose();
});

test("load failures allow an explicit retry and inference failures invalidate callbacks", async () => {
  let onFailure;
  let options;
  let calls = 0;
  const detector = engine();
  const env = harness(async (settings, onError) => {
    if (++calls === 1) throw new Error("model unavailable");
    options = settings;
    onFailure = onError;
    return detector;
  });
  await env.session.start(input());
  assert.equal(env.states.at(-1), "error");
  await env.session.start(input());
  assert.equal(env.states.at(-1), "listening");
  onFailure(new Error("inference failed"));
  options.onSpeechEnd(new Float32Array(16000));
  assert.equal(env.states.at(-1), "error");
  assert.equal(env.errors.length, 2);
  assert.equal(env.segments.length, 0);
  await new Promise(setImmediate);
  assert.equal(detector.disposals, 1);
});

test("a limit discard blocks the rest of its frame and keeps the same detector listening", async () => {
  let options;
  let creations = 0;
  const detector = engine();
  const source = input();
  const env = harness(async (settings) => { creations++; options = settings; return detector; });
  await env.session.start(source);
  const frame = new Float32Array(512);
  options.onFrameProcessed({ isSpeech: 0.9 }, frame);
  options.onSpeechStart();
  for (let index = 0; index < 443; index++) options.onFrameProcessed({ isSpeech: 0.9 }, frame);
  options.onSpeechEnd(new Float32Array(240000));
  options.onSpeechStart();
  options.onSpeechRealStart();
  options.onVADMisfire();
  assert.equal(detector.resets, 1);
  assert.equal(env.discards(), 1);
  assert.equal(detector.disposals, 0);
  assert.equal(env.errors.length, 0);
  assert.equal(env.starts(), 1);
  assert.equal(env.confirmed(), 0);
  assert.equal(env.misfires(), 0);
  assert.equal(env.segments.length, 0);
  assert.equal(env.states.at(-1), "listening");
  assert.equal(env.probabilities.at(-1), 0);

  options.onFrameProcessed({ isSpeech: 0.9 }, frame);
  options.onSpeechStart();
  options.onSpeechRealStart();
  const audio = new Float32Array(32000);
  options.onSpeechEnd(audio);
  assert.equal(env.segments.length, 1);
  assert.equal(env.segments[0].audio, audio);
  assert.equal(env.starts(), 2);
  assert.equal(env.confirmed(), 1);
  assert.equal(creations, 1);
  assert.equal(detector.starts, 1);
  assert.equal(await options.getStream(), source.stream);
  await env.session.dispose();
  assert.equal(detector.disposals, 1);
});

test("stop after a discard invalidates later frames and cannot revive the detector", async () => {
  let options;
  const detector = engine();
  const env = harness(async (settings) => { options = settings; return detector; });
  await env.session.start(input());
  const frame = new Float32Array(512);
  options.onFrameProcessed({ isSpeech: 0.9 }, frame);
  options.onSpeechStart();
  for (let index = 0; index < 443; index++) options.onFrameProcessed({ isSpeech: 0.9 }, frame);
  assert.equal(detector.resets, 1);
  await env.session.stop();
  const stateCount = env.states.length;
  options.onFrameProcessed({ isSpeech: 0.9 }, frame);
  options.onSpeechStart();
  options.onSpeechEnd(new Float32Array(16000));
  assert.equal(env.states.length, stateCount);
  assert.equal(env.states.at(-1), "idle");
  assert.equal(env.segments.length, 0);
  assert.equal(detector.starts, 1);
  assert.equal(detector.disposals, 1);
});

test("stopping inside the discard callback cannot report listening again", async () => {
  let options;
  const env = harness(async settings => { options = settings; return engine(); }, {
    onSpeechDiscarded() { void env.session.stop(); },
  });
  await env.session.start(input());
  const frame = new Float32Array(512);
  options.onFrameProcessed({ isSpeech: 0.9 }, frame);
  options.onSpeechStart();
  for (let index = 0; index < 443; index++) options.onFrameProcessed({ isSpeech: 0.9 }, frame);
  assert.equal(env.states.at(-1), "idle");
  assert.equal(env.segments.length, 0);
});

test("disposing while loading prevents later starts, callbacks and state updates", async () => {
  const loading = deferred();
  const detector = engine();
  let options;
  const env = harness(async (settings) => { options = settings; return loading.promise; });
  const starting = env.session.start(input());
  await env.session.dispose();
  const count = env.states.length;
  loading.resolve(detector);
  await starting;
  options.onSpeechStart();
  await env.session.start(input());
  assert.equal(env.states.length, count);
  assert.equal(env.starts(), 0);
  assert.equal(detector.starts, 0);
  assert.equal(detector.disposals, 1);
});

test("confirmation is emitted once per candidate and an unconfirmed end is not submitted", async () => {
  let options;
  const env = harness(async settings => { options = settings; return engine(); });
  await env.session.start(input());
  options.onSpeechRealStart();
  assert.equal(env.confirmed(), 0);
  options.onSpeechStart();
  assert.equal(env.confirmed(), 0);
  options.onSpeechEnd(new Float32Array(16000));
  assert.equal(env.segments.length, 0);
  options.onSpeechStart();
  options.onSpeechRealStart();
  options.onSpeechStart();
  options.onSpeechRealStart();
  assert.equal(env.starts(), 2);
  assert.equal(env.confirmed(), 1);
  options.onSpeechEnd(new Float32Array(16000));
  options.onSpeechRealStart();
  assert.equal(env.confirmed(), 1);
  assert.equal(env.segments.length, 1);
  await env.session.dispose();
});

test("early STT probe reports once after a submitted segment and only when connected", async () => {
  let options;
  const order = [];
  const summaries = [];
  const env = harness(async settings => { options = settings; return engine(); }, {
    onSpeechEnd: () => order.push("end"),
    onEarlySttProbe: (summary) => { order.push("probe"); summaries.push(summary); },
  });
  await env.session.start(input());
  const frame = new Float32Array(512);
  const frames = (value, count) => { for (let index = 0; index < count; index++) options.onFrameProcessed({ isSpeech: value }, frame); };

  // 확정 전 오탐과 확정되지 않은 종료는 보고하지 않는다.
  frames(0.9, 1);
  options.onSpeechStart();
  options.onVADMisfire();
  assert.equal(summaries.length, 0);

  // 0.5초(16프레임) 침묵 뒤 다시 말하면 버림, 다음 쉼은 상한 1회라 미리 보내지 않는다.
  frames(0.9, 1);
  options.onSpeechStart();
  frames(0.9, 12);
  options.onSpeechRealStart();
  frames(0.05, 16);
  frames(0.9, 3);
  frames(0.05, 43);
  options.onSpeechEnd(new Float32Array(16000));
  assert.deepEqual(order, ["end", "probe"]);
  assert.deepEqual(summaries[0], { points: 2, drafts: 1, wasted: 1, reused: false, sttCalls: 2 });

  // 다음 발화는 새로 센다.
  frames(0.9, 1);
  options.onSpeechStart();
  options.onSpeechRealStart();
  frames(0.05, 43);
  options.onSpeechEnd(new Float32Array(16000));
  assert.deepEqual(summaries[1], { points: 1, drafts: 1, wasted: 0, reused: true, sttCalls: 1 });
  await env.session.dispose();

  // 콜백이 없으면 세지 않고, 말끝 대기가 기준보다 짧으면 지점이 없다.
  const plain = harness(async settings => { options = settings; return engine(); });
  await plain.session.start(input());
  frames(0.9, 1);
  options.onSpeechStart();
  options.onSpeechRealStart();
  frames(0.05, 43);
  options.onSpeechEnd(new Float32Array(16000));
  assert.equal(plain.segments.length, 1);
  await plain.session.dispose();

  const short = [];
  const shortEnv = harness(async settings => { options = settings; return engine(); }, { onEarlySttProbe: (summary) => short.push(summary) });
  await shortEnv.session.start(input(), 500);
  frames(0.9, 1);
  options.onSpeechStart();
  options.onSpeechRealStart();
  frames(0.05, 15);
  options.onSpeechEnd(new Float32Array(16000));
  assert.deepEqual(short, [{ points: 0, drafts: 0, wasted: 0, reused: false, sttCalls: 1 }]);
  await shortEnv.session.dispose();
});

for (const stopAt of ["최소 발화 조건 충족", "발화 수집 완료"]) {
  test(`stopping from ${stopAt} state notification blocks subsequent callbacks`, async () => {
    let options;
    const emitted = [];
    const env = harness(async settings => { options = settings; return engine(); }, {
      onState(_state, message) { if (message.includes(stopAt)) void env.session.stop(); },
      onSpeechRealStart() { emitted.push("confirmed"); },
      onSpeechEnd() { emitted.push("end"); },
    });
    await env.session.start(input());
    options.onSpeechStart();
    options.onSpeechRealStart();
    options.onSpeechEnd(new Float32Array(16000));
    assert.deepEqual(emitted, stopAt === "발화 수집 완료" ? ["confirmed"] : []);
    await env.session.dispose();
  });
}
