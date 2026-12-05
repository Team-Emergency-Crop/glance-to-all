import assert from "node:assert/strict";
import { test } from "node:test";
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
    assert.match(config, /STABLE_MS = 150/);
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
    assert.equal(callbacks.stableMs, 150);
    callbacks.onChange({ part: "input", state: "recording" });
    callbacks.onChange({ part: "output", state: "receiving" });
    callbacks.onChange({ part: "session", state: "ready", sessionId: "s1" });
    assert.equal(screen.data.inputStatus, "듣는 중 · 다시 탭해 제출");
    assert.equal(screen.data.outputStatus, "답변 받는 중");
    assert.equal(screen.data.status, "연결됨");
    screen.onKeyDown({ code: "Enter", repeat: false, preventDefault() {} });
    screen.onKeyUp({ code: "Enter", preventDefault() {} });
    screen.onKeyDown({ code: "Enter", repeat: true, preventDefault() {} });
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
    // starts with the page and stops it with the camera; the uploader keeps following the session.
    const gatedDir = join(dir, "gated");
    await buildAgent(gatedDir, "wss://host/ws/session", "", "aiui_stt", false, { framesEnabled: true });
    const gatedConfig = await import(pathToFileURL(join(gatedDir, "config.js")));
    assert.equal(gatedConfig.VISION_ATTENTION, true);
    const gatedLog = [];
    let gatedSession = null, gatedChange, loopOptions;
    const gatedScript = (await readFile(join(gatedDir, "pages/index/index.ink"), "utf8")).match(/<script setup>([\s\S]*?)<\/script>/)[1]
      .replace(/^import .*;$/gm, "").replace("export default", "return");
    const gated = new Function("wx", "createAiuiVoiceClient", "CORE_WS", "METRICS_URL", "INPUT_MODE", "INCLUDE_TRANSCRIPT", "config",
      "createFrameUploader", "httpBaseFromCoreWs", "createFrameCaptureLoop", "captureJpeg", "closeCamera",
      "createAttentionFrameLoop", "recognitionFetch", gatedScript)({}, options => {
      gatedChange = options.onChange;
      return { connect() {}, session: { snapshot: () => ({ state: "ready", sessionId: gatedSession }) },
        disconnect() { gatedLog.push("disconnect"); }, dispose() { gatedLog.push("dispose"); } };
    }, "wss://host/ws/session", "", "aiui_stt", false, gatedConfig,
    options => { gatedLog.push(`fetch ${typeof options.fetch}`); return { setSession: id => gatedLog.push(`session ${id}`) }; },
    (await import(pathToFileURL(join(gatedDir, "lib/frame-uploader.js")))).httpBaseFromCoreWs,
    () => { throw new Error("fixed loop must not be used"); }, () => {}, () => gatedLog.push("close camera"),
    options => { loopOptions = options; return { start: () => gatedLog.push("start"), stop: () => gatedLog.push("stop"), pushMotion() {} }; },
    () => ({ fetch: () => {}, take: () => null }));
    gated.setData = values => Object.assign(gated.data, values);
    gated.onLoad();
    gated.onShow();
    gatedSession = "s2"; gatedChange({ part: "session", state: "ready", sessionId: gatedSession });
    assert.equal(gated.data.sessionShort, "s2");
    loopOptions.onResult({ seq: 0, status: "sent", recognition: { outcome: "UNCERTAIN", artworkId: null, title: null } });
    assert.equal(gated.data.artwork, "");
    loopOptions.onResult({ seq: 1, status: "sent", recognition: { outcome: "RECOGNIZED", artworkId: "756_27555", title: "아테나/미네르바" } });
    assert.equal(gated.data.artwork, "아테나/미네르바");
    loopOptions.onState({ state: "capturing" });
    assert.equal(gated.data.visionStatus, "촬영");
    // Demo HUD: one turn line from the session/input/output/vision states.
    assert.equal(gated.data.debug, false);
    assert.equal(gated.data.phase, "작품 보는 중");
    gatedChange({ part: "output", state: "receiving" });
    assert.equal(gated.data.phase, "작품 해설 중");
    assert.equal(gated.data.turnNo, 1);
    gatedChange({ part: "output", state: "completed" });
    gatedChange({ part: "input", state: "recording" });
    assert.equal(gated.data.phase, "듣는 중 · 탭해서 질문 보내기");
    // Vision pauses (loop stop + camera close) while a question is captured and resumes when input is idle.
    assert.deepEqual(gatedLog.slice(-2), ["stop", "close camera"]);
    gatedChange({ part: "input", state: "idle" });
    assert.equal(gatedLog.at(-1), "start");
    gatedChange({ part: "input", state: "recording" });
    gatedChange({ part: "input", state: "completed", outcome: "submitted" });
    assert.equal(gated.data.phase, "답변 준비 중");
    gatedChange({ part: "output", state: "receiving" });
    assert.equal(gated.data.phase, "답변 중");
    assert.equal(gated.data.turnNo, 2);
    gated.onHide();
    assert.equal(typeof loopOptions.takeRecognition, "function");
    // pause (stop, close) → resume (start) → pause again for the next question → page hide (stop, close)
    assert.deepEqual(gatedLog, ["fetch function", "start", "session s2", "stop", "close camera", "start", "stop", "close camera",
      "stop", "close camera", "session null", "disconnect"]);
    await assert.rejects(buildAgent(join(dir, "bad-url"), "wss://host/ws/session", "", "aiui_stt", false, { frameHttpUrl: "wss://host" }));
    await assert.rejects(buildAgent(join(dir, "bad-interval"), "wss://host/ws/session", "", "aiui_stt", false, { frameIntervalMs: 0 }));
  } finally {
    assert.ok(resolve(dir).startsWith(resolve(tmpdir()) + sep));
    await rm(dir, { recursive: true });
  }
});
