// captureJpeg(): one JPEG frame from the Rokid Glasses camera as bytes, for the glasses app's frame uploader.
// The camera opens on the first call and closes by itself after idleCloseMs without another call
// (opening takes 1.25–1.8 s, a grab from an open camera 0.4–0.55 s; AIUI Probe 6.x). close() turns it off at once.
import { createGlassesCamera } from "./glasses-camera.js";

export const DEFAULT_CAPTURE_OPTIONS = Object.freeze({
  /** Close the camera when nobody asked for a frame for this long. (ms) */
  idleCloseMs: 2000,
  /** Right after opening, frames darker than this mean luma (0–255) are skipped. */
  brightMin: 50,
  /** At most this many dark frames are skipped; then the last frame is returned anyway. */
  maxDarkSkips: 3,
});

/** createImageBlob resolves to a Blob (AIUI docs: arrayBuffer()/bytes()); bytes are taken from whichever API exists. */
export async function blobToBytes(blob) {
  if (blob instanceof ArrayBuffer || ArrayBuffer.isView(blob)) return blob;
  if (typeof blob?.arrayBuffer === "function") return blob.arrayBuffer();
  if (typeof blob?.bytes === "function") return blob.bytes();
  if (blob && typeof Response === "function") return new Response(blob).arrayBuffer();
  throw new Error("Cannot read JPEG bytes");
}

export function createCaptureJpeg({
  camera = createGlassesCamera(), options: overrides = {}, setTimer = setTimeout, clearTimer = clearTimeout,
} = {}) {
  const options = { ...DEFAULT_CAPTURE_OPTIONS, ...overrides };
  let inflight = null, idleTimer = null;

  function cancelIdle() { if (idleTimer !== null) { clearTimer(idleTimer); idleTimer = null; } }
  function armIdle() {
    cancelIdle();
    idleTimer = setTimer(() => { idleTimer = null; camera.close(); }, options.idleCloseMs);
  }

  async function shoot() {
    const fresh = !camera.isOpen;
    await camera.open();
    let bitmap = await camera.grab();
    for (let skipped = 0; fresh && skipped < options.maxDarkSkips && camera.brightness(bitmap) < options.brightMin; skipped++) {
      camera.release(bitmap);
      bitmap = await camera.grab();
    }
    try {
      return await blobToBytes(await camera.encode(bitmap));
    } finally {
      camera.release(bitmap);
    }
  }

  return {
    get isOpen() { return camera.isOpen; },
    /** Resolves to the JPEG bytes (ArrayBuffer, or Uint8Array if only Blob.bytes() exists). Concurrent calls share one frame. */
    captureJpeg() {
      if (inflight) return inflight;
      cancelIdle();
      // then(f, f) instead of finally(): only syntax already used on the device.
      inflight = shoot().then(
        bytes => { inflight = null; armIdle(); return bytes; },
        error => { inflight = null; camera.close(); throw error; }, // the next call reopens from scratch
      );
      return inflight;
    },
    /** Turns the camera off now (page hide/unload). An in-flight capture rejects. */
    close() { cancelIdle(); camera.close(); },
  };
}

let shared = null;
const instance = () => (shared ??= createCaptureJpeg());
/** Default instance for the glasses app. */
export const captureJpeg = () => instance().captureJpeg();
export const closeCamera = () => { if (shared) shared.close(); };
