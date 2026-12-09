import { cp, mkdir, readFile, writeFile } from "node:fs/promises";
import { dirname, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const root = fileURLToPath(new URL("../../", import.meta.url));
// AIUI Studio packages a single app directory, so vendor the shared runtime into lib/.
export async function syncRuntime(appDir) {
  const lib = resolve(appDir, "lib");
  await mkdir(lib, { recursive: true });
  const files = {
    "audio-input-js": ["button-speech-input.js", "recognition-input.js"],
    "audio-output-js": ["ack-cue.js", "audio-frame.js", "core-audio-output.js"],
    "core-session-js": ["aiui-voice-client.js", "core-session.js", "frame-capture-loop.js", "frame-uploader.js", "turn-metrics.js"],
    "vision-capture-js": ["attention-frame-loop.js", "attention-gate.js", "capture-jpeg.js", "capture-schedule.js", "glasses-camera.js"],
  };
  for (const [module, names] of Object.entries(files)) {
    for (const name of names) {
      const source = await readFile(resolve(root, "modules", module, name), "utf8");
      await writeFile(resolve(lib, name), source.replaceAll("../audio-input-js/", "./").replaceAll("../audio-output-js/", "./"));
    }
  }
}

export async function buildAgent(output, coreWs, metricsUrl = "", inputMode = "aiui_stt", includeTranscript = false,
  { framesEnabled = false, frameHttpUrl = "", frameIntervalMs = 1000, visionAttention = true, hudMode = "demo" } = {}) {
  const ws = new URL(coreWs);
  if (!["ws:", "wss:"].includes(ws.protocol) || ws.username || ws.password) throw new Error("Core must be a ws/wss URL without credentials");
  if (metricsUrl) {
    const url = new URL(metricsUrl);
    if (!["http:", "https:"].includes(url.protocol) || url.username || url.password) throw new Error("Invalid metric collector URL");
  }
  if (!["aiui_stt", "core_stt"].includes(inputMode)) throw new Error("Unknown input mode");
  if (frameHttpUrl) {
    const url = new URL(frameHttpUrl);
    if (!["http:", "https:"].includes(url.protocol) || url.username || url.password || url.search || url.hash) throw new Error("Invalid frame HTTP URL");
  }
  if (!Number.isSafeInteger(frameIntervalMs) || frameIntervalMs < 100) throw new Error("Frame interval must be an integer of at least 100 ms");
  await mkdir(dirname(output), { recursive: true });
  await mkdir(output); // Refuse to overwrite a previously edited/deployed agent.
  await cp(resolve(root, "apps/glasses"), output, { recursive: true });
  await syncRuntime(output);
  await writeFile(resolve(output, "config.js"), `export const CORE_WS = ${JSON.stringify(coreWs)};\nexport const METRICS_URL = ${JSON.stringify(metricsUrl)};\nexport const INPUT_MODE = ${JSON.stringify(inputMode)};\nexport const INCLUDE_TRANSCRIPT = ${Boolean(includeTranscript)};\nexport const ACK_CUE = false;\nexport const EARLY_SUBMIT = true;\nexport const HOLD_FIRST_MS = 700;\nexport const STABLE_MS = 250;\nexport const FRAMES_ENABLED = ${Boolean(framesEnabled)};\nexport const FRAME_HTTP_URL = ${JSON.stringify(frameHttpUrl)};\nexport const FRAME_INTERVAL_MS = ${frameIntervalMs};\nexport const VISION_ATTENTION = ${Boolean(visionAttention)};\nexport const HUD_MODE = ${JSON.stringify(hudMode === "debug" ? "debug" : "demo")};\n`);
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const args = process.argv.slice(2), include = args.includes("--include-transcript");
  const option = name => args.find(s => s.startsWith(name + "="))?.slice(name.length + 1);
  const frames = { framesEnabled: args.includes("--frames"), frameHttpUrl: option("--frame-http-url") ?? "",
    frameIntervalMs: Number(option("--frame-interval-ms") ?? 1000), visionAttention: !args.includes("--no-vision-attention"),
    hudMode: args.includes("--debug-hud") ? "debug" : "demo" };
  const [ws, collector = "", out = ".runtime/aiui-stt-agent", mode = "aiui_stt"] = args.filter(s =>
    s !== "--include-transcript" && s !== "--frames" && s !== "--no-vision-attention" && s !== "--debug-hud" && !s.startsWith("--frame-http-url=") && !s.startsWith("--frame-interval-ms="));
  try {
    if (args.length === 1 && args[0] === "--sync-lib") {
      await syncRuntime(resolve(root, "apps/glasses"));
      console.log("apps/glasses/lib updated from modules");
      process.exit(0);
    }
    if (!ws) throw new Error("Usage: node tools/aiui-probe/build-stt-agent.mjs CORE_WS [METRICS_URL] [NEW_OUTPUT_DIR] [aiui_stt|core_stt] [--include-transcript] [--frames] [--frame-http-url=URL] [--frame-interval-ms=N] [--no-vision-attention] [--debug-hud]");
    await buildAgent(resolve(out), ws, collector, mode, include, frames);
    console.log(resolve(out));
  } catch (error) { console.error(error.message); process.exitCode = 1; }
}
