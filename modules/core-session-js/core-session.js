export const SESSION_LIMITS = Object.freeze({
  // Web checks 64 KiB of UTF-8; AIUI may lack TextEncoder, so bound UTF-16 length (never larger than UTF-8 bytes).
  eventChars: 64 * 1024, sendBacklogBytes: 64 * 1024, readyTimeoutMs: 15000,
});
const id = value => typeof value === "string" && value.length > 0 && value.length <= 128;
const integer = value => Number.isSafeInteger(value) && value >= 0;
function object(value) {
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error("Core message must be an object");
  return value;
}

/** A WebSocket binary message as an ArrayBuffer of this realm, or null. */
export function toArrayBuffer(data) {
  if (data instanceof ArrayBuffer) return data;
  if (ArrayBuffer.isView(data)) return data.buffer.slice(data.byteOffset, data.byteOffset + data.byteLength);
  // A buffer created by the native runtime can fail instanceof; copying it yields a local ArrayBuffer.
  if (Object.prototype.toString.call(data) === "[object ArrayBuffer]") return new Uint8Array(data).slice().buffer;
  return null;
}

/**
 * Owns the one Core WebSocket and its receive branch: session/seq checks, user utterance matching and
 * auto-commentary admission, ported from Web apps/web/src/playback/core-socket.ts. Audio goes to output.
 */
export function createCoreSession({
  url, output, createSocket = address => new WebSocket(address),
  onChange = () => {}, onTranscript = () => {}, onError = () => {}, onLog = () => {}, onMetric = () => {},
  setTimer = setTimeout, clearTimer = clearTimeout,
}) {
  if (typeof url !== "string" || !url) throw new TypeError("Core WebSocket URL is required");
  for (const method of ["connect", "activate", "receive", "finish", "cancel", "stop", "disconnect", "snapshot"]) {
    if (typeof output?.[method] !== "function") throw new TypeError(`output.${method} is required`);
  }
  for (const fn of [createSocket, onChange, onTranscript, onError, onLog, setTimer, clearTimer]) {
    if (typeof fn !== "function") throw new TypeError("Core session callbacks must be functions");
  }

  let socket = null, sessionId = null, lastSeq = -1, timer = null, capabilities = {};
  let utterance = null, ref = null, input = null, disposed = false;
  let state = "idle", error = null;

  const ready = () => !!socket && !!sessionId && socket.readyState === 1;
  const current = turnId => !!ref && ref.turnId === turnId;
  function snapshot() {
    return { state: disposed ? "disposed" : state, sessionId: ready() ? sessionId : null,
      turnId: ref ? ref.turnId : null, utterance: utterance ? { ...utterance } : null,
      capabilities: { ...capabilities }, error };
  }
  function notify() {
    try { onChange(snapshot()); } catch { console.error("Core session state listener failed"); }
  }
  function log(message) {
    try { onLog(message); } catch { /* Logging must not break the receive branch. */ }
  }
  function metric(type, extra = {}) {
    try { onMetric({ type, sessionId, turnId: ref?.turnId, ...extra }); }
    catch { console.error("Core metric listener failed"); }
  }

  function close(nextState, message) {
    metric("session_disconnected");
    const closing = socket;
    if (timer !== null) clearTimer(timer);
    timer = null;
    socket = null;
    sessionId = null;
    lastSeq = -1;
    capabilities = {};
    utterance = null;
    ref = null;
    if (closing) {
      // The AIUI host may throw when a handler is set to null; live() already ignores this socket.
      for (const name of ["onmessage", "onerror", "onclose"]) {
        try { closing[name] = null; } catch { /* Stale callbacks are ignored by live(). */ }
      }
      try { closing.close(); } catch { /* Already closed. */ }
    }
    // getConnection() is already null, so input cancellation cannot send on a replaced connection.
    // One failing part must not leave the other half-cleaned.
    try { if (input) input.disconnect(); } catch { console.error("Input cleanup failed"); }
    try { output.disconnect(); } catch { console.error("Output cleanup failed"); }
    state = nextState;
    error = message;
    notify();
  }
  function fail(message) {
    if (disposed || !socket) return;
    close("error", message);
    try { onError(message); } catch { console.error("Core session error listener failed"); }
  }

  function receiveAudio(data) {
    const frame = toArrayBuffer(data);
    if (!frame) throw new Error("Core binary message must be an ArrayBuffer; set binaryType to arraybuffer");
    // Output accepts audio only for its live turn, which is always ref; it aborts that turn on invalid audio.
    output.receive(frame);
  }

  function receiveEvent(event) {
    if (event.type === "session.created") {
      if (!id(event.session_id) || (sessionId !== null && sessionId !== event.session_id)) {
        throw new Error("Invalid Core session identifier");
      }
      if (timer !== null) clearTimer(timer);
      timer = null;
      sessionId = event.session_id;
      const flags = event.capabilities;
      capabilities = flags && typeof flags === "object" && !Array.isArray(flags) ? { ...flags } : {};
      output.connect(sessionId);
      state = "ready";
      error = null;
      log(`Core session ready ${sessionId}`);
      notify();
      return;
    }
    if (event.type === "pong") return;
    if (event.type === "error" && !event.payload) throw new Error("This Core server does not support voice events");
    if (!sessionId || event.session_id !== sessionId) return;
    if (!integer(event.seq)) throw new Error("Invalid Core event sequence");
    if (event.seq <= lastSeq) return;
    lastSeq = event.seq;
    const payload = object(event.payload);

    if (event.type === "turn_start") {
      const utteranceId = payload.client_utterance_id;
      if (!id(payload.turn_id) || (utteranceId != null && !id(utteranceId))) throw new Error("Invalid Core turn identifier");
      if (utteranceId == null) {
        // A late auto commentary must not replace a question that is being recorded or answered.
        if (utterance && utterance.state !== "discarded") return;
      } else if (!utterance || utteranceId !== utterance.id || utterance.state === "discarded") return;
      // Core wire has no artwork context version; Web also uses 0 and relies on turn_cancel(artwork_changed).
      const next = { sessionId, turnId: payload.turn_id, artworkContextVersion: 0 };
      if (!output.activate(next)) return;
      ref = next;
      metric("turn_start", { utteranceId, trigger: payload.trigger ?? (utteranceId == null ? "auto_commentary" : "user_speech"), artworkId: payload.artwork_id });
      if (utteranceId == null) utterance = null;
      log(`turn_start ${utteranceId == null ? "auto_commentary" : "user_speech"} ${ref.turnId}`);
      notify();
    } else if (event.type === "transcript") {
      if (!current(payload.turn_id)) return;
      if (typeof payload.text !== "string") throw new Error("Invalid Core transcript");
      metric("transcript", { server: payload.timings, text: payload.text });
      try { onTranscript(payload.text, payload.turn_id); } catch { console.error("Transcript listener failed"); }
    } else if (event.type === "turn_end") {
      if (!current(payload.turn_id)) return;
      if (!integer(payload.total_chunks)) throw new Error("Invalid Core chunk count");
      metric("turn_end", { server: payload.timings });
      log(`turn_end ${payload.turn_id} chunks=${payload.total_chunks}`);
      // The question is answered; the next Core turn may start. Playback completion is the output's decision.
      utterance = null;
      // A turn the user stopped or that already failed locally has reported its result; its EOF is expected.
      const local = output.snapshot();
      const live = local.ref && local.ref.turnId === ref.turnId
        && (local.state === "receiving" || local.state === "draining");
      if (live && !output.finish(ref, payload.total_chunks)) {
        ref = null;
        try { onError("Core turn_end did not match the received audio"); } catch { /* Reported via output state. */ }
      }
      notify();
    } else if (event.type === "turn_cancel") {
      if (!current(payload.turn_id)) return;
      metric("turn_cancel", { reason: payload.reason });
      log(`turn_cancel ${payload.turn_id} ${typeof payload.reason === "string" ? payload.reason : "unknown"}`);
      output.cancel(ref);
      ref = null;
      if (utterance) utterance.state = "discarded";
      notify();
    } else if (event.type === "candidate_result") {
      // The button path never sends candidate_*; a result can only be stale.
    } else if (event.type === "error") {
      if (payload.turn_id && !current(payload.turn_id)) return;
      if (payload.client_utterance_id
        && (!utterance || payload.client_utterance_id !== utterance.id || utterance.state === "discarded")) return;
      if (typeof payload.code !== "string" || typeof payload.message !== "string") throw new Error("Invalid Core error");
      metric("turn_error", { reason: payload.code, server: payload.timings, utteranceId: payload.client_utterance_id });
      if (payload.turn_id || payload.client_utterance_id) {
        ref = null;
        output.stop();
        if (utterance) utterance.state = "discarded";
      }
      notify();
      try { onError(`${payload.code}: ${payload.message}`); } catch { console.error("Core session error listener failed"); }
    } else {
      throw new Error("Unsupported Core voice event");
    }
  }

  function receive(data) {
    if (typeof data !== "string") { receiveAudio(data); return; }
    if (data.length > SESSION_LIMITS.eventChars) throw new Error("Core event is too large");
    receiveEvent(object(JSON.parse(data)));
  }

  return {
    snapshot,
    connect() {
      if (disposed || socket) return false;
      let opened;
      try { opened = createSocket(url); }
      catch (failure) {
        state = "error";
        error = failure && failure.message ? failure.message : "Core connection could not be created";
        notify();
        return false;
      }
      socket = opened;
      opened.binaryType = "arraybuffer";
      const live = () => socket === opened && !disposed;
      opened.onmessage = message => {
        if (!live()) return;
        try { receive(message.data); }
        catch (failure) { fail(failure && failure.message ? failure.message : "Core message could not be handled"); }
      };
      opened.onerror = () => { if (live()) fail("Core connection failed; check the server address"); };
      opened.onclose = () => { if (live()) fail("Core connection closed"); };
      timer = setTimer(() => { if (live() && !sessionId) fail("Core session timed out"); }, SESSION_LIMITS.readyTimeoutMs);
      state = "connecting";
      error = null;
      notify();
      return true;
    },
    /** For audio-input-js getConnection: only a connection that delivered session.created. */
    getConnection() { return ready() ? { socket, sessionId } : null; },
    /** For audio-output-js sendEvent: synchronous, original session only, never retried elsewhere. */
    sendEvent(event, turnRef) {
      if (!ready() || !turnRef || turnRef.sessionId !== sessionId) throw new Error("Core connection changed");
      const sending = socket;
      let sent;
      try {
        const pending = sending.bufferedAmount;
        if (typeof pending === "number" && !(pending >= 0 && pending <= SESSION_LIMITS.sendBacklogBytes)) {
          throw new Error("Core send queue is full or invalid");
        }
        sent = sending.send(JSON.stringify(event));
      }
      catch { sent = false; }
      if (sent === false) {
        // Output records the failure first; then the connection is replaced so a new session can start.
        setTimer(() => { if (socket === sending) fail("Playback result could not be sent to Core"); }, 0);
        return false;
      }
      return true;
    },
    /**
     * Sends one finished turn-metrics record when Core advertises capabilities.client_metrics.
     * Best effort: a failure keeps the session and the record stays in local history.
     */
    sendClientMetrics(record) {
      if (!ready() || capabilities.client_metrics !== true || !record || record.session_id !== sessionId) return false;
      const timings = {};
      for (const [key, value] of Object.entries(record.client ?? {})) {
        if (/^[a-z0-9_]{1,48}$/.test(key) && Number.isFinite(value) && value >= 0) timings[key] = value;
      }
      const event = { type: "client_metrics", input_mode: record.input_mode, status: record.status, timings,
        counts: { received_count: record.received_count, underrun_count: record.underrun_count, ...record.flags } };
      if (id(record.turn_id)) event.turn_id = record.turn_id;
      if (id(record.client_utterance_id)) event.client_utterance_id = record.client_utterance_id;
      if (typeof record.reason === "string" && record.reason) event.reason = record.reason.slice(0, 128);
      for (const key of Object.keys(event.counts)) if (!integer(event.counts[key])) delete event.counts[key];
      try {
        const pending = socket.bufferedAmount;
        if (typeof pending === "number" && !(pending >= 0 && pending <= SESSION_LIMITS.sendBacklogBytes)) return false;
        return socket.send(JSON.stringify(event)) !== false;
      } catch { return false; }
    },
    /** For audio-input-js stopPlayback(id): local only, sends nothing. */
    beginUtterance(utteranceId) {
      output.stop();
      utterance = id(utteranceId) ? { id: utteranceId, state: "recording" } : null;
      ref = null;
      notify();
    },
    /** Forward every audio-input-js snapshot so a discarded question stops blocking auto commentary. */
    observeInput(inputState) {
      if (!utterance || !inputState || inputState.utteranceId !== utterance.id || inputState.state !== "idle") return;
      if (inputState.outcome === "discarded") utterance.state = "discarded";
      else if (inputState.outcome === "submitted" && utterance.state === "recording") utterance.state = "submitted";
      else return;
      notify();
    },
    attachInput(speechInput) {
      if (!speechInput || typeof speechInput.disconnect !== "function") throw new TypeError("input.disconnect is required");
      input = speechInput;
    },
    disconnect() { if (socket) close("idle", null); },
    dispose() {
      if (disposed) return;
      if (socket) close("idle", null);
      disposed = true;
      notify();
    },
  };
}
