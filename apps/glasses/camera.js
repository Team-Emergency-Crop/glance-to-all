// Camera seam of the glasses app: captureJpeg() resolves to one JPEG for the frame uploader, closeCamera() turns the camera off.
import { createCaptureJpeg } from './lib/capture-jpeg.js';

// The capture module limits only opening the camera (5 s); grab and encode have none. A cold capture takes a few seconds.
export const CAPTURE_TIMEOUT_MS = 10000;

export function createBoundedCamera({
  createCamera = createCaptureJpeg, timeoutMs = CAPTURE_TIMEOUT_MS, setTimer = setTimeout, clearTimer = clearTimeout,
} = {}) {
  let camera = null;
  function close() {
    // A camera failure must not interrupt the page's voice cleanup.
    try { if (camera) camera.close(); } catch { console.error('Camera close failed'); }
  }
  return {
    captureJpeg() {
      if (!camera) camera = createCamera();
      const used = camera;
      return new Promise((resolve, reject) => {
        const timer = setTimer(() => {
          // A stuck capture stays shared inside its instance even after close(), so the next call needs a new one.
          if (camera === used) { close(); camera = null; }
          reject(new Error('Camera capture timed out'));
        }, timeoutMs);
        used.captureJpeg().then(
          bytes => { clearTimer(timer); resolve(bytes); },
          error => { clearTimer(timer); reject(error); },
        );
      });
    },
    closeCamera: close,
  };
}

const shared = createBoundedCamera();
export const captureJpeg = () => shared.captureJpeg();
export const closeCamera = () => shared.closeCamera();
