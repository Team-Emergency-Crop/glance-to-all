// AIUI camera wrapper: open only when needed, grab frames, measure brightness, encode JPEG, close.
// Runtime APIs are injected so tests run on Node; defaults use the AIUI 0.20 globals verified on Rokid Glasses
// (AIUI Probe 2–6): getUserMedia → ImageCapture.grabFrame() 720×1280 bitmap, Canvas, createImageBlob.

export const DEFAULT_CAMERA_OPTIONS = Object.freeze({
  /** Requested size; the glasses answer with a 720×1280 portrait frame. */
  width: 1280,
  height: 720,
  /** JPEG quality sent to Core (Probe 6.x used 0.85; Vision S1 sends 0.7 from the phone). */
  jpegQuality: 0.85,
  /** getUserMedia rarely hangs; give up after this long so the next aim can retry. (ms) */
  openTimeoutMs: 5000,
});

const defaults = {
  getUserMedia: constraints => navigator.mediaDevices.getUserMedia(constraints),
  createImageCapture: track => new ImageCapture(track),
  // Probe 6.2: creating a Canvas per frame killed the agent after a few minutes, so one canvas is reused.
  createCanvas: (width, height) => new Canvas(width, height),
  encodeJpeg: (bitmap, quality) => createImageBlob(bitmap, { type: "image/jpeg", quality }),
};

/** Mean luma (0–255) of RGBA pixels. */
export function meanLuma(data) {
  let sum = 0, n = 0;
  for (let i = 0; i + 2 < data.length; i += 4) { sum += (data[i] * 77 + data[i + 1] * 150 + data[i + 2] * 29) >> 8; n++; }
  return n ? Math.round(sum / n) : 0;
}

export function createGlassesCamera({
  options: overrides = {}, now = () => Date.now(), setTimer = setTimeout, clearTimer = clearTimeout,
  getUserMedia = defaults.getUserMedia, createImageCapture = defaults.createImageCapture,
  createCanvas = defaults.createCanvas, encodeJpeg = defaults.encodeJpeg,
} = {}) {
  const options = { ...DEFAULT_CAMERA_OPTIONS, ...overrides };
  let cam = null, opening = null, generation = 0, probe = null;

  function stopStream(stream) {
    try { stream?.getTracks?.().forEach(track => track.stop()); } catch { /* already stopped */ }
  }

  return {
    get isOpen() { return cam !== null; },
    get openedAt() { return cam ? cam.openedAt : null; },
    /** Opens the camera once; concurrent calls share the same attempt. Resolves to {openMs}. */
    open() {
      if (cam) return Promise.resolve({ openMs: 0 });
      if (opening) return opening;
      const mine = ++generation, started = now();
      opening = new Promise((resolve, reject) => {
        let timedOut = false;
        const timer = setTimer(() => { timedOut = true; reject(new Error("Camera open timed out")); }, options.openTimeoutMs);
        Promise.resolve().then(() => getUserMedia({ video: { width: options.width, height: options.height } })).then(stream => {
          clearTimer(timer);
          if (timedOut) { stopStream(stream); return; } // a late stream after the timeout is closed at once
          if (mine !== generation) { stopStream(stream); reject(new Error("Camera closed while opening")); return; }
          const track = stream?.getVideoTracks?.()[0];
          if (!track) { stopStream(stream); reject(new Error("Camera has no video track")); return; }
          cam = { stream, capture: createImageCapture(track), openedAt: now() };
          resolve({ openMs: cam.openedAt - started });
        }, error => { clearTimer(timer); if (!timedOut) reject(error); });
      });
      // then(f, f) instead of finally(): only syntax already used on the device.
      const settle = () => { if (mine === generation) opening = null; };
      opening = opening.then(value => { settle(); return value; }, error => { settle(); throw error; });
      return opening;
    },
    /** Grabs one frame bitmap. The caller must release it with release(). */
    async grab() {
      if (!cam) throw new Error("Camera is not open");
      return cam.capture.grabFrame();
    },
    /** Mean luma of the frame scaled to 16 px wide; cheap enough for every first frame. */
    brightness(bitmap) {
      const w = 16, h = Math.max(1, Math.round((bitmap.height / bitmap.width) * w));
      if (!probe || probe.height !== h) {
        const canvas = createCanvas(w, h);
        probe = { canvas, context: canvas.getContext("2d"), height: h };
      }
      probe.context.drawImage(bitmap, 0, 0, w, h);
      return meanLuma(probe.context.getImageData(0, 0, w, h).data);
    },
    encode(bitmap) { return encodeJpeg(bitmap, options.jpegQuality); },
    release(bitmap) { try { bitmap?.close?.(); } catch { /* already released */ } },
    /** Stops the stream. Returns how long it was on (ms), or null if it was not open. */
    close() {
      generation++;
      opening = null;
      if (!cam) return null;
      const onMs = now() - cam.openedAt;
      stopStream(cam.stream);
      cam = null;
      return onMs;
    },
  };
}
