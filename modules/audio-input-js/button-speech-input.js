export const MAX_SPEECH_BYTES = 16000 * 2 * 15;
export const RECORDING_OPTIONS = Object.freeze({
  sampleRate: 16000, numberOfChannels: 1, format: "pcm", frameSize: 250,
});

/** AIUI RecorderManager + an already validated, shared Core connection. */
export function createButtonSpeechInput({
  recorder, getConnection, stopPlayback, createUtteranceId,
  onChange = () => {}, setTimer = setTimeout, clearTimer: clearHostTimer = clearTimeout,
}) {
  // The AIUI host throws on clearTimeout(null); a failed start can finish before the timer exists.
  const clearTimer = id => { if (id != null) clearHostTimer(id); };
  for (const method of ["start", "stop", "onFrameRecorded", "onStop", "onError"]) {
    if (typeof recorder?.[method] !== "function") throw new TypeError(`RecorderManager.${method} is required`);
  }
  // Optional: Rokid's device-verified recorder code never uses it; onError and the 15 s deadline still end the input.
  const interruptible = recorder.onInterruptionBegin !== undefined;
  if (interruptible && typeof recorder.onInterruptionBegin !== "function") {
    throw new TypeError("RecorderManager.onInterruptionBegin must be a function when provided");
  }
  for (const fn of [getConnection, stopPlayback, createUtteranceId, onChange, setTimer, clearHostTimer]) {
    if (typeof fn !== "function") throw new TypeError("Audio input callbacks must be functions");
  }

  let active = null;
  let disposed = false;
  let last = { state: "idle", utteranceId: null, byteLength: 0, outcome: null, error: null };

  function snapshot() {
    if (!active) return { ...last, state: disposed ? "disposed" : last.state };
    return {
      state: active.cleanupError ? "blocked" : active.intent ? "stopping" : active.started ? "recording" : "starting",
      utteranceId: active.id, byteLength: active.length, outcome: null, error: active.error,
    };
  }

  function notify() {
    // UI failures must not skip microphone cleanup or submit an unfinished utterance.
    try { onChange(snapshot()); } catch { console.error("Audio input state listener failed"); }
  }

  function sameConnection(attempt) {
    const current = getConnection();
    return current?.socket === attempt.socket && current?.sessionId === attempt.sessionId
      && attempt.socket.readyState === 1;
  }

  function send(attempt, data) {
    if (!sameConnection(attempt)) throw new Error("Core connection changed");
    if (attempt.socket.send(data) === false) throw new Error("Core send rejected");
  }

  function misfire(attempt) {
    if (!attempt.open) return;
    attempt.open = false;
    try {
      if (sameConnection(attempt)) send(attempt, JSON.stringify({ type: "speech_misfire", client_utterance_id: attempt.id }));
    } catch {
      attempt.error = "Core input cancellation could not be sent; reconnect before retrying";
      attempt.sendFailed = true;
    }
  }

  function discard(attempt, error) {
    if (active !== attempt) return;
    attempt.intent = "discard";
    attempt.error = error || attempt.error;
    attempt.pcm = null;
    misfire(attempt);
    requestStop(attempt);
    notify();
  }

  function finish(attempt) {
    if (active !== attempt || !attempt.stopResolved || !attempt.startSettled
      || (!attempt.stopObserved && !attempt.startFailed)) return;
    let outcome = "discarded";
    if (attempt.intent === "submit") {
      try {
        if (!attempt.length || attempt.length % 2 !== 0) throw new Error("Empty or incomplete PCM16 utterance");
        if (!sameConnection(attempt)) throw new Error("Core connection changed");
        // A runtime may not expose bufferedAmount; only a reported backlog blocks submission.
        const pending = attempt.socket.bufferedAmount;
        if (typeof pending === "number" && !(pending >= 0 && pending <= MAX_SPEECH_BYTES)) {
          throw new Error("Core audio send queue is full or invalid");
        }
        send(attempt, attempt.pcm.buffer.slice(0, attempt.length));
        send(attempt, JSON.stringify({
          type: "speech_end", client_utterance_id: attempt.id, byte_length: attempt.length,
        }));
        attempt.open = false;
        outcome = "submitted";
      } catch (error) {
        attempt.error = error?.message || "Core submission failed";
        misfire(attempt);
      }
    }
    clearTimer(attempt.timer);
    attempt.pcm = null;
    last = { state: "idle", utteranceId: attempt.id, byteLength: attempt.length, outcome, error: attempt.error };
    // A failed cancellation leaves server input uncertain; require a different connection.
    failedConnection = attempt.sendFailed ? { socket: attempt.socket, sessionId: attempt.sessionId } : null;
    active = null;
    notify();
  }

  function requestStop(attempt) {
    if (!attempt.startSettled || attempt.stopRequested) return;
    attempt.stopRequested = true;
    if (!attempt.startCalled) {
      // The recorder never started; stop() on an idle recorder may reject and falsely block restart.
      attempt.stopResolved = true;
      finish(attempt);
      return;
    }
    // Both the stop Promise and onStop matter: the final PCM callback precedes onStop.
    Promise.resolve().then(() => recorder.stop()).then(() => {
      if (active !== attempt) return;
      attempt.stopResolved = true;
      finish(attempt);
    }, () => {
      if (active !== attempt) return;
      attempt.cleanupError = true;
      attempt.error = "Microphone cleanup failed; recreate the input after device cleanup";
      attempt.intent = "discard";
      attempt.pcm = null;
      misfire(attempt);
      clearTimer(attempt.timer);
      notify();
    });
  }

  function receive(attempt, buffer) {
    if (active !== attempt || attempt.intent === "discard" || attempt.stopObserved) return;
    try {
      if (!sameConnection(attempt)) throw new Error("Core connection changed");
      const bytes = buffer instanceof ArrayBuffer ? new Uint8Array(buffer)
        : ArrayBuffer.isView(buffer) ? new Uint8Array(buffer.buffer, buffer.byteOffset, buffer.byteLength) : null;
      if (!bytes) throw new Error("Recorder frame must contain PCM bytes");
      if (attempt.length + bytes.byteLength > MAX_SPEECH_BYTES) throw new Error("Speech exceeds the 15 second PCM limit");
      attempt.pcm.set(bytes, attempt.length);
      attempt.length += bytes.byteLength;
      notify();
    } catch (error) {
      discard(attempt, error?.message || "Recorder frame failed");
    }
  }

  let failedConnection = null;

  async function start() {
    if (disposed || active) return false;
    let attempt;
    try {
      const connection = getConnection();
      if (!connection?.sessionId || connection.socket?.readyState !== 1) throw new Error("Core session is not ready");
      if (failedConnection?.socket === connection.socket && failedConnection.sessionId === connection.sessionId) {
        throw new Error("Reconnect Core after input cancellation failed");
      }
      const id = createUtteranceId();
      if (typeof id !== "string" || !id.length || id.length > 128) throw new Error("Invalid client utterance ID");
      attempt = {
        id, socket: connection.socket, sessionId: connection.sessionId,
        pcm: new Uint8Array(MAX_SPEECH_BYTES), length: 0, intent: null,
        started: false, startCalled: false, startSettled: false, startFailed: false, stopRequested: false,
        stopResolved: false, stopObserved: false, cleanupError: false, open: false,
        sendFailed: false, error: null, timer: null,
      };
      active = attempt;
      recorder.onFrameRecorded(event => receive(attempt, event?.frameBuffer));
      recorder.onStop(() => {
        if (active !== attempt) return;
        attempt.stopObserved = true;
        if (!attempt.intent) discard(attempt, "Recording stopped before submission was requested");
        finish(attempt);
      });
      recorder.onError(() => discard(attempt, "Microphone recording failed"));
      if (interruptible) recorder.onInterruptionBegin(() => discard(attempt, "Microphone recording interrupted"));
      stopPlayback(id);
      if (active !== attempt || attempt.intent === "discard") return false;
      attempt.open = true;
      send(attempt, JSON.stringify({ type: "speech_start", client_utterance_id: id }));
      attempt.timer = setTimer(() => discard(attempt, "Recording deadline exceeded"), 15000);
      notify();
      if (attempt.intent === "discard") return false;
      attempt.startCalled = true;
      await recorder.start({ ...RECORDING_OPTIONS });
      attempt.started = true;
    } catch (error) {
      if (!attempt) {
        last = { ...last, error: error?.message || "Input preparation failed" };
        notify();
        return false;
      }
      attempt.startFailed = true;
      discard(attempt, error?.message || "Microphone startup failed");
    } finally {
      if (attempt) {
        if (!attempt.startCalled) attempt.startFailed = true;
        attempt.startSettled = true;
        if (attempt.intent) requestStop(attempt);
        notify();
      }
    }
    return attempt.started && attempt.intent !== "discard";
  }

  function submit() {
    if (!active || active.intent) return false;
    active.intent = "submit";
    requestStop(active);
    notify();
    return true;
  }

  function cancel() {
    if (!active || active.intent === "discard") return false;
    discard(active, null);
    return true;
  }

  return {
    start, submit, cancel, snapshot,
    // Call on session loss/change, page exit or artwork invalidation; never sends on a new session.
    disconnect: cancel,
    dispose() { disposed = true; cancel(); notify(); },
  };
}
