export const DEFAULT_FRAME_INTERVAL_MS = 1000;
const MIN_INTERVAL_MS = 100;

/**
 * Calls the injected captureJpeg at a fixed interval and hands the result to the uploader.
 * Without captureJpeg it does nothing. No sharpness or sensor selection happens here.
 */
export function createFrameCaptureLoop({
  uploader, captureJpeg, intervalMs = DEFAULT_FRAME_INTERVAL_MS, onError = () => {},
  setTimer = setTimeout, clearTimer = clearTimeout,
}) {
  if (typeof uploader?.submit !== "function" || typeof uploader.snapshot !== "function") {
    throw new TypeError("uploader is required");
  }
  const valid = value => Number.isFinite(value) && value >= MIN_INTERVAL_MS;
  let interval = valid(intervalMs) ? intervalMs : DEFAULT_FRAME_INTERVAL_MS;
  let running = false, capturing = false, timer = null, run = 0;

  function schedule() {
    timer = setTimer(tick, interval);
  }
  async function capture() {
    const { sessionId, busy } = uploader.snapshot();
    // Do not use the camera when the frame could not be sent. Captures never overlap.
    if (!sessionId || busy || capturing) return;
    const startedRun = run;
    capturing = true;
    let jpeg;
    try { jpeg = await captureJpeg(); }
    catch {
      if (run === startedRun) {
        try { onError("capture-failed"); } catch { console.error("Frame error listener failed"); }
      }
      return;
    }
    finally { capturing = false; }
    // A frame captured before stop() is dropped; one from a replaced session is refused by the uploader.
    if (run === startedRun) void uploader.submit(sessionId, jpeg);
  }
  function tick() {
    timer = null;
    if (!running) return;
    schedule();
    capture().catch(() => console.error("Frame capture tick failed"));
  }

  return {
    snapshot: () => ({ running, capturing, intervalMs: interval }),
    /** The first capture happens one interval after start. */
    start() {
      if (running || typeof captureJpeg !== "function") return false;
      running = true;
      schedule();
      return true;
    },
    stop() {
      if (!running) return;
      running = false;
      run++;
      if (timer !== null) clearTimer(timer);
      timer = null;
    },
    setIntervalMs(value) {
      if (!valid(value)) return false;
      interval = value;
      if (timer !== null) { clearTimer(timer); schedule(); }
      return true;
    },
  };
}
