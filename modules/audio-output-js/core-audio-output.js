import { decodeCoreAudioFrame, outputSampleCount, resamplePcm16, OUTPUT_LIMITS, validId } from "./audio-frame.js";

const sameRef = (a, b) => a && b && a.sessionId === b.sessionId && a.turnId === b.turnId
  && a.artworkContextVersion === b.artworkContextVersion;
const live = turn => turn && (turn.state === "receiving" || turn.state === "draining");

/**
 * AIUI host objects may not dispatch on* properties and may throw when one is set to null, so prefer
 * addEventListener. Returns an idempotent remover that never throws; handlers still guard stale calls.
 */
function listen(target, type, handler) {
  if (typeof target.addEventListener === "function") {
    target.addEventListener(type, handler);
    return () => { try { target.removeEventListener(type, handler); } catch { /* Host cleanup is best effort. */ } };
  }
  target[`on${type}`] = handler;
  return () => { try { if (target[`on${type}`] === handler) target[`on${type}`] = null; } catch { /* Best effort. */ } };
}

/**
 * Owns a dedicated output AudioContext. The app owns the socket and validated turn selection.
 * holdFirstMs > 0 holds a turn's first chunk until the second arrives, the turn ends or holdFirstMs passes:
 * streamed TTS often sends a very short first chunk long before the rest, which plays as "작- 품".
 */
export function createCoreAudioOutput({
  sendEvent, createContext = () => new AudioContext(), onChange = () => {}, onMetric = () => {},
  holdFirstMs = 0, setTimer = setTimeout, clearTimer = clearTimeout,
}) {
  if ([sendEvent, createContext, onChange].some(fn => typeof fn !== "function")) throw new TypeError("Output callbacks are required");
  let sessionId = null, contextVersion = -1, turn = null, context = null;
  let disposed = false, transportFailed = false, deviceError = null, control = 0;
  let listenedContext = null, unlistenContext = () => {};
  // A local cue (e.g. "네,") outside any Core turn. Answer audio starts after it so the two never overlap.
  let cue = null, cueEnd = 0;
  function stopCue() {
    const playing = cue;
    cue = null; cueEnd = 0;
    if (!playing) return;
    playing.unlisten();
    try { playing.source.stop(); } catch { /* Not started or already ended. */ }
    try { playing.source.disconnect(); } catch { /* Already disconnected. */ }
  }

  function snapshot() {
    return { sessionId, ref: turn ? { ...turn.ref } : null,
      state: disposed ? "disposed" : turn?.state ?? "idle",
      playbackState: turn?.paused ? "paused" : !context ? "idle" : context.state === "running" ? "ready" : "blocked",
      receivedCount: turn?.received ?? 0, completedCount: turn?.completed ?? 0,
      totalChunks: turn?.total ?? null, heldBytes: turn?.bytes ?? 0,
      // Subtitle: the phrase of the chunk playing now (the first scheduled one not yet ended).
      caption: live(turn) && !turn.paused ? turn.scheduled.find(entry => !entry.ended)?.text ?? null : null,
      pendingCount: turn?.pending.length ?? 0, scheduledCount: turn?.scheduled.length ?? 0,
      underrunCount: turn?.underruns ?? 0, error: turn?.error ?? deviceError,
      notificationError: turn?.notificationError ?? null };
  }
  function notify() {
    try { onChange(snapshot()); } catch { console.error("Audio output state listener failed"); }
  }
  function current(t) { return !disposed && turn === t && live(t); }
  function metric(t, type, extra = {}) {
    try { onMetric({ type, sessionId: t.ref.sessionId, turnId: t.ref.turnId, ...extra }); }
    catch { console.error("Output metric listener failed"); }
  }

  function release(t) {
    if (!t.held) return;
    t.held = false;
    if (t.holdTimer != null) { clearTimer(t.holdTimer); t.holdTimer = null; }
  }
  function clear(t) {
    release(t);
    const scheduled = t.scheduled;
    t.scheduled = [];
    t.pending = [];
    t.bytes = 0;
    t.next = 0;
    for (const entry of scheduled) {
      entry.unlisten();
      try { entry.source.stop(); } catch { /* A failed start can leave an unstarted source. */ }
      try { entry.source.disconnect(); } catch { /* Continue releasing the other sources. */ }
    }
  }
  function report(t, event) {
    if (t.reported || t.ref.sessionId !== sessionId) return;
    t.reported = true;
    try {
      // Synchronous callback must send on the captured session or throw, never retry on a new socket.
      if (sendEvent(event, { ...t.ref }) === false) throw new Error("Send rejected");
    } catch {
      transportFailed = true;
      t.notificationError = "Playback result could not be sent; reconnect Core";
    }
  }
  function fail(t, error) {
    if (!current(t)) return;
    t.state = "error";
    t.error = error?.message || "Audio playback failed";
    metric(t, "output_error", { reason: "playback_error", underrunCount: t.underruns });
    clear(t);
    report(t, { type: "playback_abort", turn_id: t.ref.turnId, outcome: "error", reason: "playback_error" });
    notify();
  }
  function complete(t) {
    if (!current(t) || t.paused || t.total === null || t.completed !== t.total
      || t.pending.length || t.scheduled.length) return;
    t.state = "completed";
    report(t, { type: "playback_end", turn_id: t.ref.turnId });
    metric(t, t.notificationError ? "output_error" : "output_completed", {
      reason: t.notificationError ? "playback_report_failed" : null,
      receivedCount: t.received, underrunCount: t.underruns,
    });
  }
  function drain(t) {
    if (!current(t) || t.paused || context?.state !== "running") return;
    while (t.scheduled[0]?.ended) {
      const entry = t.scheduled.shift();
      entry.unlisten();
      try { entry.source.disconnect(); } catch { /* Already disconnected. */ }
      t.bytes -= entry.bytes;
      t.completed++;
    }
    complete(t);
  }
  function pump(t) {
    if (!current(t) || t.held || t.paused || context?.state !== "running") return;
    try {
      while (t.pending.length && t.scheduled.length < OUTPUT_LIMITS.scheduled) {
        const item = t.pending[0];
        const bytes = outputSampleCount(item.pcm, item.sampleRate, context.sampleRate) * 4;
        // Include raw, temporary float and device buffer memory before allocating either float copy.
        if (t.bytes + bytes * 2 > OUTPUT_LIMITS.heldBytes) throw new Error("Audio output exceeds memory capacity");
        const samples = resamplePcm16(item.pcm, item.sampleRate, context.sampleRate);
        const buffer = context.createBuffer(1, samples.length, context.sampleRate);
        // getChannelData is in every Web Audio version; copyToChannel is newer and may be missing.
        buffer.getChannelData(0).set(samples);
        const source = context.createBufferSource();
        const now = context.currentTime;
        let start = t.next;
        if (start <= now) {
          if (start > 0) t.underruns++;
          start = Math.max(now + 0.03, cue ? cueEnd : 0);
        }
        const entry = { source, bytes, ended: false, text: item.text ?? null, unlisten: () => {} };
        t.pending.shift();
        t.bytes += bytes - item.pcm.byteLength;
        t.scheduled.push(entry);
        source.buffer = buffer;
        source.connect(context.destination);
        entry.unlisten = listen(source, "ended", () => {
          if (!current(t) || entry.ended) return;
          entry.ended = true;
          drain(t);
          pump(t);
          notify();
        });
        t.next = start + samples.length / context.sampleRate;
        source.start(start);
        if (!t.firstScheduled) {
          t.firstScheduled = true;
          metric(t, "audio_scheduled", { leadMs: Math.max(0, start - context.currentTime) * 1000 });
        }
      }
    } catch (error) { fail(t, error); }
  }
  function contextChanged() {
    const t = turn;
    if (!current(t)) return;
    if (context.state === "closed") { fail(t, new Error("AudioContext closed during playback")); return; }
    drain(t);
    pump(t);
    notify();
  }
  async function prepare() {
    if (disposed || turn?.paused) return false;
    const operation = ++control, t = turn;
    let resuming = false;
    try {
      if (!context || context.state === "closed") {
        unlistenContext(); unlistenContext = () => {}; listenedContext = null;
        context = createContext();
      }
      if (!context || !Number.isInteger(context.sampleRate) || context.sampleRate < 8000 || context.sampleRate > 96000) {
        throw new Error("Invalid output sample rate");
      }
      if (listenedContext !== context) {
        unlistenContext = listen(context, "statechange", contextChanged);
        listenedContext = context;
      }
      deviceError = null;
      resuming = true;
      if (context.state !== "running") await context.resume();
      if (disposed || operation !== control) return false;
      contextChanged();
      return context.state === "running";
    } catch (error) {
      if (disposed || operation !== control) return false;
      deviceError = error?.message || "Output could not resume";
      // Suspended output retains its queue for an explicit retry; construction/closed-device errors abort.
      if (!resuming || !context || context.state === "closed") fail(t, error);
      notify();
      return false;
    }
  }
  function stop() {
    stopCue();
    if (!live(turn)) return false;
    metric(turn, "output_cancelled", { underrunCount: turn.underruns });
    turn.state = "cancelled";
    clear(turn);
    notify();
    return true;
  }
  function disconnect() {
    control++;
    stop();
    stopCue();
    sessionId = null;
    contextVersion = -1;
    turn = null;
    transportFailed = false;
    notify();
  }
  return {
    snapshot, prepare,
    connect(id) {
      if (disposed || !validId(id)) throw new Error("Valid Core session required");
      if (sessionId === id) return;
      disconnect();
      sessionId = id;
      notify();
    },
    activate(ref) {
      if (!ref || !validId(ref.sessionId) || !validId(ref.turnId)
        || !Number.isSafeInteger(ref.artworkContextVersion) || ref.artworkContextVersion < 0) throw new Error("Invalid Core turn reference");
      if (disposed || transportFailed || ref.sessionId !== sessionId || ref.artworkContextVersion < contextVersion
        || sameRef(turn?.ref, ref)) return false;
      stop();
      contextVersion = ref.artworkContextVersion;
      turn = { ref: { ...ref }, state: "receiving", received: 0, completed: 0, total: null,
        pending: [], scheduled: [], bytes: 0, next: 0, underruns: 0,
        paused: false, reported: false, error: null, notificationError: null };
      void prepare();
      notify();
      return true;
    },
    setContext(version) {
      if (disposed || !sessionId || !Number.isSafeInteger(version) || version <= contextVersion) return false;
      contextVersion = version;
      stop();
      return true;
    },
    receive(frame) {
      const t = turn;
      if (!current(t)) return false;
      try {
        const item = decodeCoreAudioFrame(frame);
        if (item.sessionId !== sessionId || item.turnId !== t.ref.turnId) return false;
        if (item.index < t.received) return false;
        if (t.total !== null || item.index !== t.received) throw new Error("Unexpected audio chunk sequence");
        if (t.pending.length + t.scheduled.length >= OUTPUT_LIMITS.items
          || t.bytes + item.pcm.byteLength > OUTPUT_LIMITS.heldBytes) throw new Error("Audio receive capacity exceeded");
        t.pending.push(item);
        t.bytes += item.pcm.byteLength;
        t.received++;
        if (t.received === 1 && holdFirstMs > 0) {
          t.held = true;
          t.holdTimer = setTimer(() => { t.holdTimer = null; release(t); pump(t); notify(); }, holdFirstMs);
        } else release(t);
        metric(t, "audio_received", { index: item.index, server: item.timings });
        pump(t);
        notify();
        return t.state !== "error";
      } catch (error) { fail(t, error); return false; }
    },
    finish(ref, total) {
      const t = turn;
      if (!current(t) || !sameRef(t.ref, ref)) return false;
      if (!Number.isSafeInteger(total) || total < 0 || total !== t.received
        || (t.total !== null && t.total !== total)) { fail(t, new Error("Core turn_end count mismatch")); return false; }
      t.total = total;
      t.state = "draining";
      release(t);
      pump(t);
      complete(t);
      notify();
      return true;
    },
    cancel(ref) { return sameRef(turn?.ref, ref) ? stop() : false; },
    // Barge-in, server error/cancel and context invalidation do not send playback_abort.
    stop,
    /**
     * Plays a short PCM16LE mono cue now, outside any Core turn, and returns its lead in ms or null.
     * Synchronous: plays only on an already running context (a question turn has prepared it). Never reports to Core.
     */
    playCue(pcm, sampleRate) {
      if (disposed || !context || context.state !== "running" || !(pcm instanceof ArrayBuffer) || !pcm.byteLength) return null;
      try {
        stopCue();
        const samples = resamplePcm16(pcm, sampleRate, context.sampleRate);
        const buffer = context.createBuffer(1, samples.length, context.sampleRate);
        buffer.getChannelData(0).set(samples);
        const source = context.createBufferSource();
        const start = context.currentTime + 0.03;
        source.buffer = buffer;
        source.connect(context.destination);
        const playing = { source, unlisten: () => {} };
        playing.unlisten = listen(source, "ended", () => {
          if (cue !== playing) return;
          playing.unlisten();
          try { source.disconnect(); } catch { /* Already disconnected. */ }
          cue = null; cueEnd = 0;
        });
        cue = playing;
        cueEnd = start + samples.length / context.sampleRate;
        source.start(start);
        return (start - context.currentTime) * 1000;
      } catch {
        stopCue();
        return null;
      }
    },
    stopByUser() {
      stopCue();
      const t = turn;
      if (!live(t)) return false;
      t.state = "cancelled";
      clear(t);
      report(t, { type: "playback_abort", turn_id: t.ref.turnId, outcome: "stopped", reason: "user_stop" });
      metric(t, "output_cancelled", { reason: "user_stop", underrunCount: t.underruns });
      notify();
      return true;
    },
    async pause() {
      const t = turn;
      if (!current(t)) return false;
      t.paused = true;
      const operation = ++control;
      notify();
      try { if (context) await context.suspend(); }
      catch (error) { if (operation === control) fail(t, error); return false; }
      return current(t) && operation === control;
    },
    async resume() {
      if (!live(turn) || disposed) return false;
      turn.paused = false;
      const ok = await prepare();
      complete(turn);
      notify();
      return ok;
    },
    disconnect,
    async dispose() {
      if (disposed) return;
      disconnect();
      disposed = true;
      if (context) {
        unlistenContext(); unlistenContext = () => {}; listenedContext = null;
        try { await context.close(); } catch { deviceError = "AudioContext cleanup failed"; }
      }
      notify();
    },
  };
}
