import assert from "node:assert/strict";
import { mock, test } from "node:test";
import { mkdtemp, readFile, rm, access } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join, resolve, sep } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { buildAgent } from "../build-stt-agent.mjs";

test("packages a complete agent, keeps local imports inside it, and refuses overwrite", async () => {
  const dir = await mkdtemp(join(tmpdir(), "glance-agent-")), target = join(dir, "agent");
  try {
    await buildAgent(target, "ws://localhost/ws/session", "http://localhost:8788/metrics");
    const page = await readFile(join(target, "pages/index/index.ink"), "utf8");
    const config = await readFile(join(target, "config.js"), "utf8");
    assert.match(config, /INCLUDE_TRANSCRIPT = false/);
    assert.match(config, /ACK_CUE = false/);
    assert.match(config, /EARLY_SUBMIT = true/);
    assert.match(config, /HOLD_FIRST_MS = 700/);
    assert.match(config, /STABLE_MS = 250/);
    assert.match(config, /FRAMES_ENABLED = false/);
    assert.match(config, /FRAME_HTTP_URL = ""/);
    assert.match(config, /FRAME_INTERVAL_MS = 1000/);
    assert.match(config, /VISION_ATTENTION = true/);
    assert.match(config, /HUD_MODE = "demo"/);
    await access(join(target, "lib/ack-cue.js"));
    await access(join(target, "camera.js"));
    await access(join(target, "lib/recognition-input.js"));
    await access(join(target, "lib/audio-frame.js"));
    await access(join(target, "lib/turn-metrics.js"));
    const lib = await import(pathToFileURL(join(target, "lib/aiui-voice-client.js")));
    assert.equal(typeof lib.createAiuiVoiceClient, "function");
    const appDir = fileURLToPath(new URL("../../../apps/glasses/", import.meta.url));
    for (const name of ["ack-cue.js", "audio-frame.js", "button-speech-input.js", "core-audio-output.js", "core-session.js",
      "recognition-input.js", "aiui-voice-client.js", "turn-metrics.js", "frame-uploader.js", "frame-capture-loop.js",
      "capture-jpeg.js", "glasses-camera.js", "attention-frame-loop.js", "attention-gate.js", "capture-schedule.js"]) {
      assert.equal(await readFile(join(target, "lib", name), "utf8"), await readFile(join(appDir, "lib", name), "utf8"),
        `${name}: run build-stt-agent.mjs --sync-lib after editing modules`);
    }
    assert.match(page, /from '..\/..\/lib\/aiui-voice-client.js'/);
    assert.deepEqual(JSON.parse(await readFile(join(target, "app.json"), "utf8")).permissions, ["RECORD_AUDIO", "INTERNET", "CAMERA"]);
    // The packaged camera seam resolves its imports inside the agent and does not touch device APIs on load.
    const seam = await import(pathToFileURL(join(target, "camera.js")));
    assert.equal(typeof seam.captureJpeg, "function");
    assert.equal(typeof seam.closeCamera, "function");
    await assert.rejects(buildAgent(target, "ws://localhost/ws/session"), /EEXIST/);
    await assert.rejects(buildAgent(join(dir, "bad"), "https://localhost"));
    const script = page.match(/<script setup>([\s\S]*?)<\/script>/)[1]
      .replace(/^import .*;$/gm, "").replace("export default", "return");
    let taps = 0, disconnected = 0, connects = 0, closed = 0, callbacks;
    const factory = new Function("wx", "createAiuiVoiceClient", "CORE_WS", "METRICS_URL", "INPUT_MODE", "INCLUDE_TRANSCRIPT", "config", "closeCamera", script);
    const screen = factory({}, options => {
      callbacks = options;
      return { connect() { connects++; }, session: { snapshot: () => ({ state: "ready" }) },
        prepare() {}, tap() { taps++; }, disconnect() { disconnected++; } };
    }, "ws://localhost", "", "aiui_stt", false, {}, () => { closed++; });
    screen.setData = values => Object.assign(screen.data, values);
    screen.onLoad();
    // An older config.js without the flags uses the measured final setting.
    assert.equal(callbacks.ackCue, false);
    assert.equal(callbacks.earlySubmit, true);
    assert.equal(callbacks.holdFirstMs, 700);
    assert.equal(callbacks.stableMs, 250);
    callbacks.onChange({ part: "input", state: "recording" });
    callbacks.onChange({ part: "output", state: "receiving" });
    callbacks.onChange({ part: "session", state: "ready", sessionId: "s1" });
    assert.equal(screen.data.inputStatus, "듣는 중 · 다시 탭해 제출");
    assert.equal(screen.data.outputStatus, "답변 받는 중");
    assert.equal(screen.data.status, "연결됨");
    screen.onKeyDown({ code: "Enter", repeat: false, preventDefault() {} });
    screen.onKeyUp({ code: "Enter", preventDefault() {} });
    screen.onKeyDown({ code: "Enter", repeat: true, preventDefault() {} });
    // Long press (onVoiceWakeup 'assistant') toggles subtitles; a repeat within 1 s is the same press.
    mock.timers.enable({ apis: ["setTimeout", "Date"], now: 10_000 });
    try {
      let prevented = 0;
      const press = () => screen.onVoiceWakeup({ keyword: "assistant", preventDefault() { prevented++; } });
      callbacks.onChange({ part: "output", state: "draining", caption: "첫 문장." });
      assert.equal(screen.data.caption, ""); // off by default
      press(); press();
      assert.equal(prevented, 2);
      assert.equal(screen.data.captionOn, true);
      assert.equal(screen.data.caption, "자막 켜짐");
      mock.timers.tick(1500);
      assert.equal(screen.data.caption, "첫 문장.");
      callbacks.onChange({ part: "output", state: "draining", caption: "둘째 문장." });
      assert.equal(screen.data.caption, "둘째 문장.");
      callbacks.onChange({ part: "output", state: "completed", caption: null });
      assert.equal(screen.data.caption, "");
      mock.timers.tick(1000);
      press();
      assert.equal(screen.data.captionOn, false);
      assert.equal(screen.data.caption, "자막 꺼짐");
      mock.timers.tick(1500);
      callbacks.onChange({ part: "output", state: "draining", caption: "셋째 문장." });
      assert.equal(screen.data.caption, "");
      screen.onVoiceWakeup({ keyword: "other", preventDefault() { prevented++; } });
      assert.equal(prevented, 3);
    } finally { mock.timers.reset(); }
    screen.onHide();
    assert.equal(taps, 1); assert.equal(connects, 1); assert.equal(disconnected, 1); assert.equal(closed, 1);

    // Enabled frames follow the shared session and the page lifecycle.
    const framesDir = join(dir, "frames");
    await buildAgent(framesDir, "wss://host/ws/session", "", "aiui_stt", false, { framesEnabled: true, frameIntervalMs: 500, visionAttention: false });
    const built = await import(pathToFileURL(join(framesDir, "config.js")));
    assert.equal(built.FRAMES_ENABLED, true);
    assert.equal(built.FRAME_INTERVAL_MS, 500);
    assert.equal(built.VISION_ATTENTION, false);
    const log = [];
    let sessionId = null, change;
    const framed = new Function("wx", "createAiuiVoiceClient", "CORE_WS", "METRICS_URL", "INPUT_MODE", "INCLUDE_TRANSCRIPT", "config",
      "createFrameUploader", "httpBaseFromCoreWs", "createFrameCaptureLoop", "captureJpeg", "closeCamera", script)({}, options => {
      change = options.onChange;
      return { connect() {}, session: { snapshot: () => ({ state: "ready", sessionId }) }, disconnect() { log.push("disconnect"); },
        dispose() { log.push("dispose"); } };
    }, "wss://host/ws/session", "", "aiui_stt", false, built,
    options => { log.push(options.baseUrl); return { setSession: id => log.push(`session ${id}`) }; },
    (await import(pathToFileURL(join(framesDir, "lib/frame-uploader.js")))).httpBaseFromCoreWs,
    options => { log.push(`interval ${options.intervalMs}`); return { start: () => log.push("start"), stop: () => log.push("stop") }; },
    undefined, () => log.push("close camera"));
    framed.setData = values => Object.assign(framed.data, values);
    framed.onLoad();
    framed.onShow();
    sessionId = "s1"; change({ part: "session", state: "ready", sessionId });
    framed.onHide();
    framed.onUnload();
    assert.deepEqual(log, ["https://host", "interval 500", "start", "session s1", "stop", "close camera", "session null",
      "disconnect", "stop", "close camera", "session null", "dispose"]);

    // Vision attention (default): the gated loop shares the uploader, reads results through the wrapped fetch,
    // and gets IMU samples only between onShow and onHide.
    const gatedDir = join(dir, "gated");
    await buildAgent(gatedDir, "wss://host/ws/session", "", "aiui_stt", false, { framesEnabled: true });
    const gatedConfig = await import(pathToFileURL(join(gatedDir, "config.js")));
    assert.equal(gatedConfig.VISION_ATTENTION, true);
    const glog = [], sensors = [];
    class FakeSensor {
      constructor(kind, options) { this.kind = kind; this.frequency = options.frequency; sensors.push(this); }
      addEventListener(name, fn) { this.listener = fn; }
      start() { glog.push(`start ${this.kind}`); }
      stop() { glog.push(`stop ${this.kind}`); }
    }
    let loopOptions;
    let gatedChange;
    const aims = [];
    const gated = new Function("wx", "createAiuiVoiceClient", "CORE_WS", "METRICS_URL", "INPUT_MODE", "INCLUDE_TRANSCRIPT", "config",
      "createFrameUploader", "httpBaseFromCoreWs", "createFrameCaptureLoop", "createAttentionFrameLoop", "recognitionFetch",
      "captureJpeg", "closeCamera", "Accelerometer", "Gyroscope", script)({}, options => (gatedChange = options.onChange, { connect() {},
      session: { snapshot: () => ({ state: "ready", sessionId: null }) }, disconnect() {}, dispose() {},
      metrics: { observe: event => aims.push(event) } }),
    "wss://host/ws/session", "", "aiui_stt", false, gatedConfig,
    options => { glog.push(typeof options.fetch === "function" ? "uploader wrapped" : "uploader plain"); return { setSession() {} }; },
    () => "https://host",
    () => { throw new Error("fixed loop must not be used"); },
    options => { loopOptions = options; return { start: () => glog.push("loop start"), stop: () => glog.push("loop stop"),
      pushMotion: (t, accel, gyro) => glog.push(`motion ${accel ? accel.z : "none"} ${gyro.x}`) }; },
    () => ({ fetch: () => {}, take: () => null }),
    async () => new Uint8Array([1]), () => glog.push("close camera"),
    class extends FakeSensor { constructor(o) { super("accel", o); } },
    class extends FakeSensor { constructor(o) { super("gyro", o); } });
    gated.setData = values => Object.assign(gated.data, values);
    gated.onLoad();
    assert.equal(typeof loopOptions.closeCamera, "function");
    assert.equal(typeof loopOptions.takeRecognition, "function");
    gated.onShow();
    gated.onShow(); // sensors are not started twice
    assert.deepEqual(sensors.map(s => [s.kind, s.frequency]), [["accel", 100], ["gyro", 100]]);
    sensors[0].x = 0; sensors[0].y = 0; sensors[0].z = 9.8; sensors[0].listener();
    sensors[1].x = 0.1; sensors[1].y = 0; sensors[1].z = 0; sensors[1].listener();
    // Demo HUD (default): artwork name from RECOGNIZED results only, one turn line, turn count, vision state.
    assert.equal(gated.data.debug, false);
    gatedChange({ part: "session", state: "ready", sessionId: "s2" });
    assert.equal(gated.data.phase, "탭해서 질문하기");
    loopOptions.onResult({ seq: 0, status: "sent", sinceAimMs: 300,
      recognition: { outcome: "UNCERTAIN", artworkId: null, title: null } });
    assert.equal(gated.data.artwork, "");
    loopOptions.onResult({ seq: 1, status: "sent", sinceAimMs: 600,
      recognition: { outcome: "RECOGNIZED", artworkId: "art_02", title: "아테나/미네르바" } });
    assert.equal(gated.data.artwork, "아테나/미네르바");
    // Only the recognized frame's aim goes to the turn metrics (perceived commentary start).
    assert.deepEqual(aims, [{ type: "aim_recognized", sessionId: null, sinceAimMs: 600, artworkId: "art_02" }]);
    loopOptions.onState({ state: "capturing", gate: "AIMING" });
    assert.equal(gated.data.visionStatus, "촬영");
    assert.equal(gated.data.phase, "작품 보는 중");
    gatedChange({ part: "output", state: "receiving" });
    assert.equal(gated.data.phase, "작품 해설 중");
    assert.equal(gated.data.turnNo, 1);
    gatedChange({ part: "output", state: "completed" });
    loopOptions.onState({ state: "idle", gate: "IDLE" });
    assert.equal(gated.data.phase, "탭해서 질문하기");
    // Microphone in use: sensors, loop and camera stop; idle input brings them back.
    gatedChange({ part: "input", state: "starting" });
    assert.equal(gated.data.phase, "마이크 준비 중");
    gatedChange({ part: "input", state: "recording" }); // already paused
    assert.equal(gated.visionPaused, true);
    gatedChange({ part: "input", state: "idle", outcome: "submitted" });
    assert.equal(gated.data.phase, "답변 준비 중");
    gatedChange({ part: "output", state: "receiving" });
    assert.equal(gated.data.phase, "답변 중");
    assert.equal(gated.data.turnNo, 2);
    gatedChange({ part: "output", state: "completed" });
    gatedChange({ part: "input", state: "idle" }); // already running
    // Hidden while paused: input ending does not restart Vision; onShow does.
    gatedChange({ part: "input", state: "recording" });
    gated.onHide();
    gatedChange({ part: "input", state: "idle", outcome: "cancelled" });
    assert.deepEqual(glog, ["uploader wrapped", "loop start", "start accel", "start gyro", "loop start", "motion 9.8 0.1",
      "stop accel", "stop gyro", "loop stop", "close camera",
      "loop start", "start accel", "start gyro",
      "stop accel", "stop gyro", "loop stop", "close camera",
      "loop stop", "close camera"]);
    gated.onShow();
    assert.deepEqual(glog.slice(-3), ["loop start", "start accel", "start gyro"]);
    gated.onHide();
    await assert.rejects(buildAgent(join(dir, "bad-url"), "wss://host/ws/session", "", "aiui_stt", false, { frameHttpUrl: "wss://host" }));
    await assert.rejects(buildAgent(join(dir, "bad-interval"), "wss://host/ws/session", "", "aiui_stt", false, { frameIntervalMs: 0 }));
  } finally {
    assert.ok(resolve(dir).startsWith(resolve(tmpdir()) + sep));
    await rm(dir, { recursive: true });
  }
});
