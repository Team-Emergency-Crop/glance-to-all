import assert from "node:assert/strict";
import { test } from "node:test";
import { MicrophoneSession } from "../src/vad/microphone.ts";

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}

async function scenario(run) {
  const changes = [];
  const levels = [];
  const logs = [];
  const contexts = [];
  const requests = [];
  const frames = new Map();
  let nextFrame = 0;
  let requestMedia;
  let resumeContext = () => Promise.resolve();

  class FakeContext {
    state = "suspended";
    sampleRate = 48000;
    sourceDisconnected = false;
    analyserDisconnected = false;
    closeCalls = 0;
    constructor() { contexts.push(this); }
    async resume() { await resumeContext(); this.state = "running"; }
    async close() { this.closeCalls++; this.state = "closed"; }
    createMediaStreamSource() {
      return {
        connect() {},
        disconnect: () => { this.sourceDisconnected = true; },
      };
    }
    createAnalyser() {
      return {
        fftSize: 2048,
        getFloatTimeDomainData: (samples) => samples.fill(0.05),
        disconnect: () => { this.analyserDisconnected = true; },
      };
    }
  }

  const replacements = {
    isSecureContext: true,
    AudioContext: FakeContext,
    navigator: { mediaDevices: { getUserMedia: (constraints) => {
      requests.push(constraints);
      return requestMedia();
    } } },
    requestAnimationFrame: (callback) => {
      frames.set(++nextFrame, callback);
      return nextFrame;
    },
    cancelAnimationFrame: (id) => frames.delete(id),
  };
  const originals = new Map();
  for (const [name, value] of Object.entries(replacements)) {
    originals.set(name, Object.getOwnPropertyDescriptor(globalThis, name));
    Object.defineProperty(globalThis, name, { configurable: true, writable: true, value });
  }

  function stream(settings = { sampleRate: 44100, channelCount: 1 }) {
    const track = new EventTarget();
    Object.assign(track, {
      readyState: "live", muted: false, label: "Test microphone", stopCalls: 0,
      getSettings: () => settings,
      stop() { this.stopCalls++; this.readyState = "ended"; },
    });
    return { track, getTracks: () => [track], getAudioTracks: () => [track] };
  }

  const session = new MicrophoneSession({
    onChange: (state, message, info) => changes.push({ state, message, info }),
    onLevel: (level) => levels.push(level),
    onLog: (message) => logs.push(message),
  });
  const environment = {
    session, changes, levels, logs, contexts, requests, frames, stream,
    media: (callback) => { requestMedia = callback; },
    resume: (callback) => { resumeContext = callback; },
  };
  try {
    await run(environment);
  } finally {
    await session.dispose();
    for (const [name, descriptor] of originals) {
      if (descriptor) Object.defineProperty(globalThis, name, descriptor);
      else delete globalThis[name];
    }
  }
}

test("start/stop/restart releases every track, node, meter frame and context", () => scenario(async (env) => {
  const streams = [env.stream(), env.stream()];
  assert.equal(env.session.getInput(), null);
  env.media(() => Promise.resolve(streams[env.requests.length - 1]));
  for (let index = 0; index < 2; index++) {
    await env.session.start();
    assert.equal(env.changes.at(-1).state, "running");
    assert.equal(env.session.getInput().stream, streams[index]);
    assert.equal(env.session.getInput().audioContext, env.contexts[index]);
    assert.equal(env.changes.at(-1).info.sampleRate, 44100);
    assert.equal(env.changes.at(-1).info.contextSampleRate, 48000);
    const [frame, callback] = env.frames.entries().next().value;
    env.frames.delete(frame);
    callback(100);
    assert.ok(env.levels.at(-1) > 0);
    await env.session.stop();
    assert.equal(env.changes.at(-1).state, "idle");
    assert.equal(env.session.getInput(), null);
    assert.equal(env.levels.at(-1), 0);
    assert.equal(streams[index].track.readyState, "ended");
    assert.equal(env.contexts[index].state, "closed");
    assert.equal(env.contexts[index].sourceDisconnected, true);
    assert.equal(env.contexts[index].analyserDisconnected, true);
    assert.equal(env.frames.size, 0);
  }
}));

test("permission denial releases the context and allows an explicit retry", () => scenario(async (env) => {
  env.media(() => Promise.reject(new DOMException("Denied", "NotAllowedError")));
  await env.session.start();
  assert.equal(env.changes.at(-1).state, "error");
  assert.match(env.changes.at(-1).message, /권한/);
  assert.equal(env.contexts[0].state, "closed");
  const input = env.stream({});
  env.media(() => Promise.resolve(input));
  await env.session.start();
  assert.equal(env.changes.at(-1).state, "running");
  assert.equal(env.changes.at(-1).info.sampleRate, undefined);
}));

test("stop during device cleanup waits until input can be started again", () => scenario(async (env) => {
  const input = env.stream();
  env.media(() => Promise.resolve(input));
  await env.session.start();
  const closing = deferred();
  env.contexts[0].close = () => closing.promise;
  input.track.dispatchEvent(new Event("mute"));
  let stopped = false;
  const stopping = env.session.stop().then(() => { stopped = true; });
  await new Promise(setImmediate);
  assert.equal(stopped, false);
  assert.equal(env.changes.at(-1).state, "stopping");
  closing.resolve();
  await stopping;
  assert.equal(env.changes.at(-1).state, "idle");
  const next = env.stream();
  env.media(() => Promise.resolve(next));
  await env.session.start();
  assert.equal(env.session.getInput().stream, next);
}));

test("stopping during permission wait rejects a late stream without reviving input", () => scenario(async (env) => {
  const permission = deferred();
  env.media(() => permission.promise);
  const starting = env.session.start();
  await new Promise(setImmediate);
  assert.equal(env.requests.length, 1);
  assert.equal(env.session.getInput(), null);
  await env.session.stop();
  const input = env.stream();
  permission.resolve(input);
  await starting;
  assert.equal(input.track.readyState, "ended");
  assert.equal(env.changes.at(-1).state, "idle");
  assert.equal(env.frames.size, 0);
}));

test("an old permission result cannot stop or overwrite a newer session", () => scenario(async (env) => {
  const oldPermission = deferred();
  env.media(() => oldPermission.promise);
  const oldStart = env.session.start();
  await new Promise(setImmediate);
  await env.session.stop();
  const current = env.stream();
  env.media(() => Promise.resolve(current));
  await env.session.start();
  const late = env.stream();
  oldPermission.resolve(late);
  await oldStart;
  assert.equal(late.track.readyState, "ended");
  assert.equal(current.track.readyState, "live");
  assert.equal(env.changes.at(-1).state, "running");
  assert.equal(env.contexts[1].state, "running");
}));

test("a late rejection does not overwrite the new input state", () => scenario(async (env) => {
  const oldPermission = deferred();
  env.media(() => oldPermission.promise);
  const oldStart = env.session.start();
  await new Promise(setImmediate);
  await env.session.stop();
  env.media(() => Promise.resolve(env.stream()));
  await env.session.start();
  oldPermission.reject(new DOMException("Denied", "NotAllowedError"));
  await oldStart;
  assert.equal(env.changes.at(-1).state, "running");
}));

test("a stop while AudioContext is preparing never opens the microphone", () => scenario(async (env) => {
  const resume = deferred();
  env.resume(() => resume.promise);
  env.media(() => Promise.resolve(env.stream()));
  const starting = env.session.start();
  await env.session.stop();
  resume.resolve();
  await starting;
  assert.equal(env.requests.length, 0);
  assert.equal(env.contexts[0].closeCalls, 1);
  assert.equal(env.changes.at(-1).state, "idle");
}));

test("repeated starts while waiting issue only one permission request", () => scenario(async (env) => {
  const permission = deferred();
  env.media(() => permission.promise);
  const first = env.session.start();
  await env.session.start();
  await new Promise(setImmediate);
  assert.equal(env.requests.length, 1);
  permission.resolve(env.stream());
  await first;
  await env.session.start();
  assert.equal(env.requests.length, 1);
}));

for (const event of ["ended", "mute"]) {
  test(`device ${event} stops input without automatic fallback or restart`, () => scenario(async (env) => {
    const input = env.stream();
    env.media(() => Promise.resolve(input));
    await env.session.start();
    input.track.dispatchEvent(new Event(event));
    await new Promise(setImmediate);
    assert.equal(input.track.readyState, "ended");
    assert.equal(env.contexts[0].state, "closed");
    assert.equal(env.requests.length, 1);
    assert.equal(env.changes.at(-1).state, "idle");
  }));
}

test("disposing during a permission request releases any late input", () => scenario(async (env) => {
  const permission = deferred();
  env.media(() => permission.promise);
  const starting = env.session.start();
  await new Promise(setImmediate);
  await env.session.dispose();
  const count = env.changes.length;
  const input = env.stream();
  permission.resolve(input);
  await starting;
  await env.session.start();
  assert.equal(input.track.readyState, "ended");
  assert.equal(env.changes.length, count);
  assert.equal(env.requests.length, 1);
}));

test("insecure contexts do not request microphone permission", () => scenario(async (env) => {
  globalThis.isSecureContext = false;
  await env.session.start();
  assert.equal(env.changes.at(-1).state, "error");
  assert.equal(env.requests.length, 0);
  assert.equal(env.contexts.length, 0);
}));
