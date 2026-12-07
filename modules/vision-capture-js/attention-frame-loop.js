// Attention-gated frame loop for the glasses app. Replaces a fixed-interval capture loop:
// frames are captured only while the wearer aims (IMU attention gate), on the capture schedule
// (burst 3 → 1 s → 3 s, 3 s once confirmed), and the aim stops after 2 NO_ARTWORK in a row.
// Camera: captureJpeg()/closeCamera() (capture-jpeg.js). When aiming ends, captureJpeg's idle timer
// closes the camera after 2 s, which is the grace period for a quick re-aim.
// Upload: any uploader with submit(sessionId, jpeg) and snapshot().sessionId. The uploader does not
// read the response, so recognitionFetch() wraps its fetch and hands each frame's outcome to the loop.
import { createAttentionGate, glassesRotation } from "./attention-gate.js";
import { createCaptureSchedule } from "./capture-schedule.js";

const OUTCOMES = new Set(["RECOGNIZED", "UNCERTAIN", "UNKNOWN", "NO_ARTWORK"]);

/** Core RecognizeFrameResponse JSON → {outcome, artworkId, title}. Only RECOGNIZED names an artwork. */
export function parseRecognition(body) {
  const raw = typeof body?.outcome === "string" ? body.outcome.replace(/^RECOGNITION_OUTCOME_/, "") : "";
  const outcome = OUTCOMES.has(raw) ? raw : "ERROR";
  const selected = outcome === "RECOGNIZED" ? body?.selected_artwork : null;
  const artworkId = typeof selected?.artwork_id === "string" && selected.artwork_id ? selected.artwork_id : null;
  if (outcome === "RECOGNIZED" && !artworkId) return { outcome: "ERROR", artworkId: null, title: null };
  return { outcome, artworkId, title: artworkId && typeof selected.title === "string" ? selected.title : null };
}

/**
 * Wraps fetch so frame responses are read before the uploader sees them. The uploader only checks ok/status,
 * so consuming the JSON body here is safe. take(seq) returns the outcome of that frame_seq once.
 */
export function recognitionFetch(send = (...args) => fetch(...args)) {
  const results = new Map();
  const wrapped = (url, init) => Promise.resolve(send(url, init)).then(response => {
    const match = /[?&]frame_seq=(\d+)/.exec(String(url));
    if (!match || !response?.ok || typeof response.json !== "function") return response;
    const seq = Number(match[1]);
    return Promise.resolve().then(() => response.json()).then(
      body => { results.set(seq, parseRecognition(body)); return response; },
      () => { results.set(seq, { outcome: "ERROR", artworkId: null, title: null }); return response; },
    );
  });
  return {
    fetch: wrapped,
    take(seq) {
      const value = results.get(seq) ?? null;
      results.delete(seq);
      if (results.size > 16) results.clear(); // results of frames the loop dropped
      return value;
    },
  };
}

export const DEFAULT_LOOP_OPTIONS = Object.freeze({
  /** Poll interval while waiting for the next scheduled frame. (ms) */
  pollMs: 50,
});

export function createAttentionFrameLoop({
  uploader, captureJpeg, closeCamera, takeRecognition,
  gate = createAttentionGate(),
  // captureJpeg already skips dark frames after opening, so the schedule's brightness check is off.
  schedule = createCaptureSchedule({ brightMin: 0 }),
  options: overrides = {}, now = () => Date.now(), setTimer = setTimeout,
  sleep = ms => new Promise(resolve => setTimer(resolve, ms)),
  onResult = () => {}, onState = () => {}, onError = () => {},
}) {
  if (typeof uploader?.submit !== "function" || typeof uploader.snapshot !== "function") throw new TypeError("uploader is required");
  if (typeof captureJpeg !== "function" || typeof closeCamera !== "function") throw new TypeError("captureJpeg and closeCamera are required");
  if (typeof takeRecognition !== "function") throw new TypeError("takeRecognition is required");
  const options = { ...DEFAULT_LOOP_OPTIONS, ...overrides };
  // doneAim: an aim whose loop ended by itself (NO_ARTWORK stop or capture error); retried on the next aim only.
  let running = false, aimId = 0, doneAim = -1, loop = null, state = "idle";

  const emit = (fn, value) => { try { fn(value); } catch { console.error("Vision listener failed"); } };
  const session = () => uploader.snapshot().sessionId || null;
  const wanted = () => running && gate.state === "AIMING" && session() !== null;
  function setState(next) { if (next !== state) { state = next; emit(onState, { state, gate: gate.state }); } }
  function shut() { try { closeCamera(); } catch { console.error("Camera close failed"); } }

  async function run() {
    const current = aimId, aimStartedAt = now();
    schedule.start(aimStartedAt);
    while (wanted() && current === aimId) {
      if (schedule.stopped) { doneAim = current; shut(); setState("stopped"); return; }
      if (!schedule.due(now(), 255)) { await sleep(options.pollMs); continue; }
      const sessionId = session();
      setState("capturing");
      let jpeg;
      try { jpeg = await captureJpeg(); }
      catch { doneAim = current; shut(); setState("error"); emit(onError, "capture-failed"); return; }
      if (!wanted() || current !== aimId || session() !== sessionId) continue;
      const result = await uploader.submit(sessionId, jpeg);
      if (result.status === "skipped" || result.status === "discarded") { await sleep(options.pollMs); continue; }
      const recognition = (result.status === "sent" ? takeRecognition(result.seq) : null)
        ?? { outcome: "ERROR", artworkId: null, title: null };
      schedule.observe(now(), recognition.outcome, recognition.artworkId);
      emit(onResult, { ...result, recognition, sinceAimMs: now() - aimStartedAt });
    }
    // Aim ended: captureJpeg closes the camera after its idle time unless the next aim reuses it.
    if (!running || session() === null) shut();
    setState(running ? "idle" : "stopped");
  }

  function kick() {
    if (loop || !wanted() || aimId === doneAim) return;
    const done = () => { loop = null; kick(); };
    loop = run().then(done, error => { emit(onError, String(error?.message || error)); done(); });
  }

  return {
    get state() { return state; },
    snapshot: () => ({ running, state, attention: gate.state, capturing: loop !== null }),
    /** One sensor sample: accel {x,y,z} m/s², gyro {x,y,z} rad/s (AIUI Accelerometer/Gyroscope). */
    pushMotion(timeMs, accel, gyro) {
      const before = gate.state;
      const snap = gate.push(timeMs, { accel: accel ?? null, rotation: glassesRotation(gyro) });
      if (snap.state === "AIMING" && before !== "AIMING") aimId++;
      kick(); // also starts an aim that was waiting for a Core session
      return snap;
    },
    start() { if (running) return false; running = true; kick(); return true; },
    stop() { if (!running) return; running = false; aimId++; shut(); setState("stopped"); },
  };
}
