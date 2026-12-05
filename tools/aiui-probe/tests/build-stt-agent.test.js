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
      "capture-jpeg.js", "glasses-camera.js"]) {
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
    await buildAgent(framesDir, "wss://host/ws/session", "", "aiui_stt", false, { framesEnabled: true, frameIntervalMs: 500 });
    const built = await import(pathToFileURL(join(framesDir, "config.js")));
    assert.equal(built.FRAMES_ENABLED, true);
    assert.equal(built.FRAME_INTERVAL_MS, 500);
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
    await assert.rejects(buildAgent(join(dir, "bad-url"), "wss://host/ws/session", "", "aiui_stt", false, { frameHttpUrl: "wss://host" }));
    await assert.rejects(buildAgent(join(dir, "bad-interval"), "wss://host/ws/session", "", "aiui_stt", false, { frameIntervalMs: 0 }));
  } finally {
    assert.ok(resolve(dir).startsWith(resolve(tmpdir()) + sep));
    await rm(dir, { recursive: true });
  }
});
