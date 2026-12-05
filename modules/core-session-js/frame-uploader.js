import { toArrayBuffer } from "./core-session.js";

// Core accepts at most 4 MiB per frame (apps/core main.py MAX_FRAME_BYTES).
export const FRAME_LIMITS = Object.freeze({ maxBytes: 4 * 1024 * 1024, requestTimeoutMs: 15000 });

/** wss://host/ws/session -> https://host (ws -> http). Returns "" for anything else. */
export function httpBaseFromCoreWs(coreWs) {
  // A regular expression because the AIUI runtime is not known to provide URL.
  const match = /^(ws|wss):\/\/([^/?#@\s]+)(?=[/?#]|$)/i.exec(typeof coreWs === "string" ? coreWs : "");
  return match ? `${match[1].toLowerCase() === "wss" ? "https" : "http"}://${match[2]}` : "";
}

/**
 * Sends one JPEG at a time to POST /api/sessions/{id}/frames, ported from Web apps/web/src/capture/frame-uploader.ts.
 * submit never rejects; every outcome is returned and kept in snapshot().last.
 */
export function createFrameUploader({
  baseUrl, fetch: send = (...args) => fetch(...args), onStatus = () => {},
  setTimer = setTimeout, clearTimer = clearTimeout,
}) {
  if (typeof baseUrl !== "string" || !baseUrl) throw new TypeError("Core HTTP URL is required");
  const base = baseUrl.replace(/\/+$/, "");
  let sessionId = null, nextSeq = 0, active = null, last = null;

  const snapshot = () => ({ sessionId, nextSeq, busy: active !== null, last: last ? { ...last } : null });
  function report(result) {
    last = result;
    try { onStatus({ ...result }); } catch { console.error("Frame status listener failed"); }
    return result;
  }
  // The slot is released first, so a runtime without AbortController still ignores the old request.
  function drop() {
    const request = active;
    active = null;
    if (!request) return;
    clearTimer(request.timer);
    try { request.controller?.abort(); } catch { /* The late response is ignored anyway. */ }
    request.settle({ status: "discarded", seq: request.seq });
  }

  return {
    snapshot,
    /** A different value discards the in-flight request and restarts frame_seq at 0. */
    setSession(next) {
      const value = typeof next === "string" && next ? next : null;
      if (value === sessionId) return;
      const dropped = active;
      sessionId = value;
      nextSeq = 0;
      last = null;
      drop();
      if (dropped) report({ status: "discarded", seq: dropped.seq });
    },
    /** capturedSessionId is the session at capture time; a frame from another session is not sent. */
    submit(capturedSessionId, jpeg) {
      const skip = reason => Promise.resolve({ status: "skipped", reason });
      if (sessionId === null) return skip("no-session");
      if (capturedSessionId !== sessionId) return skip("stale-session");
      if (active) return skip("busy");
      let body = null;
      try { body = toArrayBuffer(jpeg); } catch { /* Reported below. */ }
      if (!body || body.byteLength === 0) return Promise.resolve(report({ status: "invalid", reason: "empty-or-not-bytes" }));
      if (body.byteLength > FRAME_LIMITS.maxBytes) return Promise.resolve(report({ status: "invalid", reason: "too-large" }));

      // Core consumes a received number, so a failed number is never reused.
      const seq = nextSeq++;
      return new Promise(settle => {
        const request = { seq, settle, timer: null,
          controller: typeof AbortController === "function" ? new AbortController() : null };
        active = request;
        const done = result => {
          if (active !== request) return;
          active = null;
          clearTimer(request.timer);
          settle(report(result));
        };
        request.timer = setTimer(() => {
          done({ status: "failed", seq, reason: "timeout" });
          try { request.controller?.abort(); } catch { /* Already reported. */ }
        }, FRAME_LIMITS.requestTimeoutMs);
        const url = `${base}/api/sessions/${encodeURIComponent(capturedSessionId)}/frames?frame_seq=${seq}`;
        new Promise(resolve => resolve(send(url, { method: "POST", headers: { "Content-Type": "image/jpeg" }, body,
          ...(request.controller ? { signal: request.controller.signal } : {}) })))
          .then(response => done(response.ok ? { status: "sent", seq }
            : { status: "rejected", seq, httpStatus: response.status }))
          // The error message may carry the server address, so only the category is kept.
          .catch(() => done({ status: "failed", seq, reason: "network" }));
      });
    },
  };
}
