import assert from "node:assert/strict";
import { test } from "node:test";
import { VisitSession } from "../src/visit-session.ts";

const tick = () => new Promise(setImmediate);
function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}

function scenario() {
  const calls = [];
  const states = [];
  const input = { stream: {}, audioContext: {} };
  let microphoneInput = null;
  let permission = deferred();
  let model = deferred();
  let closing = Promise.resolve();
  const core = {
    ready: false,
    connect(url) { calls.push(["core.start", url]); },
    discardSpeech() { calls.push(["core.discardSpeech"]); },
    disconnect() {
      calls.push(["core.stop"]);
      this.ready = false;
      visit.observeCoreState("idle", "Core 연결을 종료했습니다.");
    },
  };
  const microphone = {
    start() {
      calls.push(["microphone.start"]);
      visit.observeMicrophoneState("starting", "권한 대기");
      return permission.promise;
    },
    getInput: () => microphoneInput,
    stop() {
      calls.push(["microphone.stop"]);
      microphoneInput = null;
      visit.observeMicrophoneState("stopping", "입력 정리 중");
      return closing;
    },
  };
  const vad = {
    start(value) { calls.push(["vad.start", value]); return model.promise; },
    stop() {
      calls.push(["vad.stop"]);
      visit.observeVadState("idle", "감지 종료");
      return Promise.resolve();
    },
  };
  const visit = new VisitSession(core, microphone, vad, (state, message) => states.push({ state, message }));
  return {
    visit, core, microphone, vad, calls, states, input,
    count: name => calls.filter(call => call[0] === name).length,
    microphoneReady() {
      microphoneInput = input;
      visit.observeMicrophoneState("running", "입력 중");
      permission.resolve();
    },
    coreReady() { core.ready = true; visit.observeCoreState("ready", "세션 생성 완료"); },
    modelReady() { model.resolve(); },
    permission: () => permission,
    model: () => model,
    closing: value => { closing = value; },
    retry() { permission = deferred(); model = deferred(); closing = Promise.resolve(); },
    async ready() {
      visit.start("ws://local");
      this.coreReady();
      this.microphoneReady();
      this.modelReady();
      await tick();
      assert.equal(visit.state, "ready");
    },
  };
}

for (const first of ["core", "microphone"]) {
  test(`one start activates input before connecting; ${first} ready first still waits for both and VAD`, async () => {
    const env = scenario();
    env.visit.start("ws://local/ws/session");
    assert.deepEqual(env.calls, [["microphone.start"], ["core.start", "ws://local/ws/session"]]);
    assert.equal(env.visit.state, "starting");
    if (first === "core") env.coreReady();
    else env.microphoneReady();
    await tick();
    assert.equal(env.count("vad.start"), 0);
    if (first === "core") env.microphoneReady();
    else env.coreReady();
    await tick();
    assert.equal(env.count("vad.start"), 1);
    assert.equal(env.calls.find(call => call[0] === "vad.start")[1], env.input);
    assert.equal(env.visit.state, "starting");
    env.modelReady();
    await tick();
    assert.equal(env.visit.state, "ready");
    assert.equal(env.states.filter(change => change.state === "ready").length, 1);
    env.visit.stop();
    await tick();
    assert.equal(env.visit.state, "idle");
    assert.equal(env.core.ready, false);
    assert.equal(env.microphone.getInput(), null);
  });
}

test("duplicate start/readiness cannot open a second input, socket or VAD; cleanup blocks restart", async () => {
  const env = scenario();
  env.visit.start("ws://local");
  env.visit.start("ws://duplicate");
  env.coreReady();
  env.microphoneReady();
  await tick();
  env.coreReady();
  env.visit.start("ws://duplicate");
  assert.equal(env.count("microphone.start"), 1);
  assert.equal(env.count("core.start"), 1);
  assert.equal(env.count("vad.start"), 1);
  const closing = deferred();
  env.closing(closing.promise);
  env.visit.stop();
  env.visit.stop();
  env.visit.start("ws://too-soon");
  assert.equal(env.visit.state, "stopping");
  assert.equal(env.count("core.start"), 1);
  assert.equal(env.count("microphone.stop"), 1);
  closing.resolve();
  await tick();
  assert.equal(env.visit.state, "idle");
});

for (const pending of ["permission", "model"]) {
  test(`stop during ${pending} wait blocks late completion and old results after explicit restart`, async () => {
    const env = scenario();
    env.visit.start("ws://old");
    env.coreReady();
    if (pending === "model") env.microphoneReady();
    await tick();
    const oldResult = pending === "permission" ? env.permission() : env.model();
    env.visit.stop("탭이 숨겨져 종료했습니다.");
    await tick();
    assert.equal(env.visit.state, "idle");
    env.retry();
    env.visit.start("ws://new");
    env.coreReady();
    env.microphoneReady();
    await tick();
    oldResult.resolve();
    await tick();
    assert.equal(env.visit.state, "starting");
    env.modelReady();
    await tick();
    assert.equal(env.visit.state, "ready");
    assert.equal(env.states.filter(change => change.state === "ready").length, 1);
    env.visit.stop();
    await tick();
  });
}

test("Core's idle then error closes input and VAD while retaining the failure for an explicit retry", async () => {
  const env = scenario();
  env.visit.start("ws://local");
  env.microphoneReady();
  env.coreReady();
  await tick();
  env.core.disconnect();
  env.visit.observeCoreState("error", "Core 세션 응답 시간이 초과됐습니다.");
  env.modelReady();
  await tick();
  assert.equal(env.visit.state, "error");
  assert.match(env.states.at(-1).message, /응답 시간이 초과/);
  assert.equal(env.microphone.getInput(), null);
  assert.equal(env.count("vad.stop"), 1);
  assert.equal(env.states.some(change => change.state === "ready"), false);
  env.retry();
  env.visit.start("ws://retry");
  assert.equal(env.visit.state, "starting");
  env.visit.stop();
  await tick();
});

for (const component of ["microphone", "vad"]) {
  test(`${component} failure during initial preparation stops the whole visit`, async () => {
    const env = scenario();
    env.visit.start("ws://local");
    env.coreReady();
    if (component === "vad") { env.microphoneReady(); await tick(); }
    if (component === "microphone") env.visit.observeMicrophoneState("error", "마이크 권한 거부");
    else env.visit.observeVadState("error", "VAD 모델 로딩 실패");
    await tick();
    assert.equal(env.visit.state, "error");
    assert.equal(env.core.ready, false);
    assert.equal(env.count("core.stop"), 1);
    assert.equal(env.count("microphone.stop"), 1);
    assert.equal(env.count("vad.stop"), 1);
    env.modelReady();
    env.permission().resolve();
    await tick();
    assert.equal(env.visit.state, "error");
  });
}

test("an immediate input failure does not connect Core; a WebSocket constructor failure releases input", async () => {
  const unsupported = scenario();
  unsupported.microphone.start = () => {
    unsupported.visit.observeMicrophoneState("error", "HTTPS가 필요합니다.");
    return Promise.resolve();
  };
  unsupported.visit.start("ws://local");
  await tick();
  assert.equal(unsupported.count("core.start"), 0);
  assert.equal(unsupported.visit.state, "error");

  const env = scenario();
  env.core.connect = () => { throw new Error("잘못된 Core 주소"); };
  env.visit.start("invalid");
  await tick();
  assert.equal(env.visit.state, "error");
  assert.equal(env.count("microphone.stop"), 1);
  assert.match(env.states.at(-1).message, /잘못된 Core 주소/);
});

for (const component of ["microphone", "vad-error", "vad-idle"]) {
  test(`${component} loss after readiness releases input and recovers without reconnecting Core`, async () => {
    const env = scenario();
    await env.ready();
    const closing = deferred();
    env.closing(closing.promise);
    if (component === "microphone") env.visit.observeMicrophoneState("stopping", "장치 중단");
    else env.visit.observeVadState(component === "vad-error" ? "error" : "idle", "감지 중단");
    assert.equal(env.visit.state, "input-stopping");
    assert.equal(env.visit.active, true);
    assert.equal(env.core.ready, true);
    assert.equal(env.count("core.discardSpeech"), 1);
    assert.equal(env.count("core.stop"), 0);
    assert.equal(env.microphone.getInput(), null);
    env.visit.retryInput();
    env.visit.start("ws://duplicate");
    env.visit.observeVadState("idle", "정리 콜백");
    assert.equal(env.count("microphone.start"), 1);
    assert.equal(env.count("microphone.stop"), 1);
    closing.resolve();
    await tick();
    assert.equal(env.visit.state, "input-error");
    env.retry();
    env.visit.retryInput();
    env.visit.retryInput();
    assert.equal(env.visit.state, "recovering");
    assert.equal(env.count("microphone.start"), 2);
    assert.equal(env.count("core.start"), 1);
    env.microphoneReady();
    await tick();
    assert.equal(env.count("vad.start"), 2);
    assert.equal(env.visit.state, "recovering");
    env.modelReady();
    await tick();
    assert.equal(env.visit.state, "ready");
    assert.equal(env.count("core.stop"), 0);
    env.visit.stop();
    await tick();
    assert.equal(env.visit.state, "idle");
    assert.equal(env.count("core.stop"), 1);
  });
}

test("failed input recovery keeps Core and allows another explicit retry", async () => {
  const env = scenario();
  env.visit.retryInput();
  assert.equal(env.count("microphone.start"), 0);
  await env.ready();
  env.visit.retryInput();
  assert.equal(env.count("microphone.start"), 1);
  env.visit.observeVadState("error", "추론 실패");
  await tick();
  env.retry();
  env.visit.retryInput();
  env.visit.observeMicrophoneState("error", "권한 거부");
  await tick();
  assert.equal(env.visit.state, "input-error");
  assert.match(env.states.at(-1).message, /권한 거부/);
  assert.equal(env.core.ready, true);
  assert.equal(env.count("core.stop"), 0);
  env.retry();
  env.visit.retryInput();
  env.microphoneReady();
  env.modelReady();
  await tick();
  assert.equal(env.visit.state, "ready");
  assert.equal(env.count("core.start"), 1);
  env.visit.stop();
  await tick();
});

for (const pending of ["permission", "model"]) {
  for (const result of ["resolve", "reject"]) {
    test(`late ${pending} ${result} cannot change a later input retry in the same Core session`, async () => {
      const env = scenario();
      await env.ready();
      env.visit.observeVadState("error", "추론 실패");
      await tick();
      env.retry();
      env.visit.retryInput();
      if (pending === "model") { env.microphoneReady(); await tick(); }
      const oldResult = pending === "permission" ? env.permission() : env.model();
      env.visit.observeMicrophoneState("error", "입력 중단");
      await tick();
      env.retry();
      env.visit.retryInput();
      env.microphoneReady();
      await tick();
      const count = env.count("vad.start");
      oldResult[result](new Error("이전 입력 결과"));
      await tick();
      assert.equal(env.visit.state, "recovering");
      assert.equal(env.count("vad.start"), count);
      env.modelReady();
      await tick();
      assert.equal(env.visit.state, "ready");
      assert.equal(env.core.ready, true);
      assert.equal(env.count("core.start"), 1);
      env.visit.stop();
      await tick();
    });
  }
}

for (const pending of ["permission", "model"]) {
  test(`ending a visit during input ${pending} recovery blocks late completion`, async () => {
    const env = scenario();
    await env.ready();
    env.visit.observeVadState("error", "추론 실패");
    await tick();
    env.retry();
    env.visit.retryInput();
    if (pending === "model") { env.microphoneReady(); await tick(); }
    const oldResult = pending === "permission" ? env.permission() : env.model();
    env.visit.stop();
    await tick();
    oldResult.resolve();
    await tick();
    assert.equal(env.visit.state, "idle");
    assert.equal(env.core.ready, false);
    assert.equal(env.microphone.getInput(), null);
  });
}

test("ending during input cleanup waits for that cleanup; Core loss still ends the visit", async () => {
  const env = scenario();
  await env.ready();
  const closing = deferred();
  env.closing(closing.promise);
  env.visit.observeVadState("error", "추론 실패");
  env.core.disconnect();
  env.visit.observeCoreState("error", "서버 연결 종료");
  await tick();
  assert.equal(env.visit.state, "stopping");
  assert.equal(env.count("microphone.stop"), 1);
  closing.resolve();
  await tick();
  assert.equal(env.visit.state, "error");
  assert.match(env.states.at(-1).message, /서버 연결 종료/);
  assert.equal(env.states.some(change => change.state === "input-error"), false);
});
