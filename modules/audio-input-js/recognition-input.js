/**
 * Tap start / tap submit, using AIUI SpeechRecognition instead of uploading PCM.
 * interimResults also keeps the latest non-final text; a host that rejects it falls back to final-only.
 * earlySubmit sends final+interim text shortly after the second tap and aborts recognition instead of waiting
 * for its end. Recognition trails speech, so an unsettled text (interim tail or Han characters, which the
 * Korean recognizer emits only before it settles) waits until it is final, or unchanged for stableMs; at
 * settleCapMs a still-unsettled text falls back to the normal final-result wait.
 */
export function createRecognitionInput({
  getConnection, isSupported, stopPlayback, createUtteranceId,
  createRecognition = () => new SpeechRecognition(), onChange = () => {}, onMetric = () => {},
  setTimer = setTimeout, clearTimer: clearHostTimer = clearTimeout,
  interimResults = false, earlySubmit = false, stableMs = 250, settleCapMs = 600,
}) {
  // The AIUI host throws on clearTimeout(null); unset timers are normal here.
  const clearTimer = id => { if (id != null) clearHostTimer(id); };
  let active = null, disposed = false, failedSocket = null;
  let last = { state: "idle", utteranceId: null, outcome: null, error: null, text: "" };
  // Final segments plus the latest interim tail (empty unless interim results arrive).
  const live = a => [a.text, a.interim].filter(Boolean).join(" ").trim();
  const HAN = /[\u3400-\u9fff\uf900-\ufaff]/;
  const clearSettle = a => { clearTimer(a.settle); clearTimer(a.stable); a.settle = a.stable = null; };
  function snapshot() {
    return { ...(active ? { state: active.state, utteranceId: active.id, outcome: null,
      error: active.error, text: live(active) } : last), ...(disposed ? { state: "disposed" } : {}) };
  }
  function notify() { try { onChange(snapshot()); } catch { console.error("Recognition state listener failed"); } }
  function metric(a, type, extra = {}) {
    try { onMetric({ type, sessionId: a.sessionId, utteranceId: a.id, ...extra }); }
    catch { console.error("Recognition metric listener failed"); }
  }
  function connected(a) {
    const c = getConnection();
    return c && c.socket === a.socket && c.sessionId === a.sessionId && a.socket.readyState === 1;
  }
  function send(a, event) {
    if (!connected(a)) throw new Error("Core connection changed");
    const wire = JSON.stringify(event);
    // JSON escapes lone surrogates; count UTF-8 without requiring TextEncoder in AIUI.
    if (encodeURIComponent(wire).replace(/%[A-F\d]{2}/g, "x").length > 4096) throw new Error("Question exceeds Core event limit");
    const pending = a.socket.bufferedAmount;
    if (typeof pending === "number" && !(pending >= 0 && pending <= 65536)) throw new Error("Core send backlog exceeded");
    if (a.socket.send(wire) === false) throw new Error("Core send rejected");
  }
  function misfire(a) {
    if (!a.open) return;
    a.open = false;
    try { if (connected(a)) send(a, { type: "speech_misfire", client_utterance_id: a.id }); }
    catch { failedSocket = a.socket; a.error = "Input cancellation failed; reconnect Core"; }
  }
  function submitText(a, text) {
    if (text.length > 1000) throw new Error("Recognition result exceeds 1000 characters");
    send(a, { type: "question_text", client_utterance_id: a.id, text });
    a.open = false;
    a.submittedText = text;
  }
  // Early submit after the tap: why is "final" (no interim tail), "stable" (unchanged) or "cap" (time limit).
  function sendEarly(a, why) {
    if (active !== a || a.intent !== "settle") return;
    const text = live(a);
    const unsettled = !text || HAN.test(text);
    if (unsettled && why !== "cap") return;
    clearSettle(a);
    // Still unsettled at the limit: wait for the recognizer's final result as without early submit.
    if (unsettled) { a.intent = "submit"; stop(a); notify(); return; }
    try { submitText(a, text); }
    catch (error) { a.error = error.message; discard(a, "input_error"); return; }
    a.intent = "early";
    metric(a, "input_submitted", { text, early: true, settle: why });
    stop(a); notify();
  }
  function restartStable(a) {
    clearTimer(a.stable);
    a.stable = setTimer(() => sendEarly(a, "stable"), stableMs);
  }
  function finish(a) {
    if (active !== a || !a.ended || a.intent === "collect") return;
    let outcome = "discarded";
    const text = live(a);
    if (a.intent === "early") {
      // The question was already sent at the tap; this end only closes the recognizer.
      if (a.submittedText) outcome = "submitted";
    } else if (a.intent === "submit" && !a.error && !text) {
      a.reason = "empty_result"; // Submitting without speech is a normal discard, not an input error.
    } else if (a.intent === "submit" && !a.error) {
      try { submitText(a, text); outcome = "submitted"; } catch (error) { a.error = error.message; }
    }
    if (outcome === "discarded") misfire(a);
    clearTimer(a.deadline); clearTimer(a.finalization); clearTimer(a.cleanup); clearSettle(a);
    last = { state: "idle", utteranceId: a.id, outcome, error: a.error, text: a.submittedText ?? text };
    active = null;
    if (!(a.intent === "early" && outcome === "submitted")) {
      metric(a, outcome === "submitted" ? "input_submitted" : "input_discarded",
        { reason: a.reason || (a.error ? "input_error" : null), text: outcome === "submitted" ? a.submittedText : "" });
    }
    notify();
  }
  function waitForEnd(a) {
    if (a.cleanup != null) return;
    a.cleanup = setTimer(() => {
      if (active !== a || a.ended) return;
      a.intent = "discard"; a.reason = "cleanup_timeout";
      a.error ||= "Recognition cleanup not confirmed";
      a.state = "blocked";
      misfire(a);
      metric(a, "input_discarded", { reason: a.reason });
      notify();
    }, 3000);
  }
  function stop(a) {
    if (!a.started || a.ended) { finish(a); return; }
    try {
      if (a.intent === "discard" || a.intent === "early") { waitForEnd(a); a.engine.abort(); }
      else if (!a.stopCalled) {
        a.stopCalled = true;
        // stop() ends capture; remote finalization can outlast microphone cleanup.
        a.finalization = setTimer(() => {
          if (active !== a || a.ended || a.intent !== "submit") return;
          a.error = "Recognition result timed out";
          discard(a, "recognition_timeout");
        }, 15000);
        a.engine.stop();
      }
    } catch (error) {
      a.error = error.message; a.intent = "discard";
      clearTimer(a.finalization); waitForEnd(a);
      a.state = "blocked"; misfire(a); notify();
    }
  }
  function discard(a, reason) {
    if (active !== a) return false;
    clearTimer(a.deadline); clearTimer(a.finalization); clearSettle(a);
    a.intent = "discard"; a.reason = reason; a.state = "stopping";
    misfire(a); stop(a); notify();
    return true;
  }
  return {
    snapshot,
    async start() {
      if (disposed || active) return false;
      const c = getConnection();
      if (!c || c.socket === failedSocket || !isSupported()) {
        last = { ...last, outcome: "discarded", error: "Core text input is not ready or supported" }; notify(); return false;
      }
      const a = { id: createUtteranceId(), socket: c.socket, sessionId: c.sessionId,
        state: "starting", text: "", intent: "collect", error: null, open: false,
        started: false, running: false, ended: false, cleanup: null, deadline: null, finalization: null };
      if (typeof a.id !== "string" || !a.id || a.id.length > 128) throw new TypeError("Valid utterance ID required");
      active = a;
      metric(a, "input_start");
      try {
        stopPlayback(a.id);
        send(a, { type: "speech_start", client_utterance_id: a.id }); a.open = true;
        const engine = a.engine = createRecognition();
        // Studio may reject interim results; start() below falls back to final-only once.
        engine.lang = "ko-KR"; engine.continuous = true; engine.interimResults = interimResults;
        engine.addEventListener("start", () => {
          a.running = true;
          if (active !== a || a.intent === "discard") return;
          a.state = a.intent === "submit" ? "stopping" : "recording";
          metric(a, "recognition_ready"); notify();
        });
        engine.addEventListener("result", event => {
          if (active !== a || a.intent === "discard" || a.intent === "early" || a.ended) return;
          if (!event?.results || !Number.isInteger(event.results.length) || event.results.length > 1000) {
            discard(a, "recognition_error"); return;
          }
          const finals = [], interims = [];
          for (let i = 0; i < event.results.length; i++) {
            const part = event.results[i];
            if (typeof part?.[0]?.transcript !== "string") continue;
            (part.isFinal ? finals : interims).push(part[0].transcript);
          }
          a.text = finals.join(" ").trim();
          a.interim = interims.join(" ").trim();
          if (a.interim && !a.interimSeen) { a.interimSeen = true; metric(a, "interim_result"); }
          if (live(a).length > 1000) { discard(a, "text_too_long"); return; }
          notify();
          if (a.intent === "settle") {
            if (!a.interim && !HAN.test(live(a))) sendEarly(a, "final");
            else restartStable(a);
          }
        });
        engine.addEventListener("error", event => {
          if (active !== a || a.ended || a.intent === "discard" || a.intent === "early") return;
          const details = [event?.error, event?.message].filter(value => typeof value === "string" && value);
          a.error = ["Speech recognition failed", ...details].join(": ");
          console.error("[speech-recognition-error]", a.error);
          discard(a, "recognition_error");
        });
        engine.addEventListener("end", () => {
          if (active !== a) return;
          a.ended = true;
          clearTimer(a.cleanup); a.cleanup = null;
          metric(a, "recognition_end");
          if (a.intent === "collect") {
            if (!live(a)) { discard(a, "empty_result"); return; }
            a.state = "recognized"; notify();
            return;
          }
          // Ended during the settle wait: submit the final text the normal way.
          if (a.intent === "settle") { clearSettle(a); a.intent = "submit"; }
          finish(a);
        });
        a.deadline = setTimer(() => discard(a, "input_timeout"), 15000);
        notify();
        a.started = true;
        try { await engine.start(); }
        catch (error) {
          // A host that rejects interim results never started; retry once final-only.
          if (!engine.interimResults || a.running || active !== a) throw error;
          engine.interimResults = false;
          metric(a, "interim_unsupported");
          await engine.start();
        }
        if (active === a && a.intent !== "collect") stop(a);
        else if (active !== a && a.intent === "discard") {
          try { engine.abort(); } catch { /* Only this old recognition instance can be affected. */ }
        }
        return active === a || last.outcome === "submitted";
      } catch (error) {
        a.error = error?.message || "Speech recognition could not start";
        // A start that fails before the host's start event never runs and never emits end; waiting for
        // that end would block every later tap. A recognition that did start still waits for its end.
        a.ended = !a.started || !a.running;
        discard(a, "start_error");
        return false;
      }
    },
    submit() {
      const a = active;
      if (!a || a.intent !== "collect" || disposed) return false;
      clearTimer(a.deadline); a.deadline = null;
      metric(a, "input_stop");
      const text = live(a);
      if (earlySubmit && text && a.running && !a.ended) {
        a.intent = "settle"; a.state = "stopping";
        if (!a.interim && !HAN.test(text)) { sendEarly(a, "final"); return true; }
        // Recognition trails speech; give the last words a moment to arrive.
        a.settle = setTimer(() => sendEarly(a, "cap"), settleCapMs);
        restartStable(a);
        notify();
        return true;
      }
      a.intent = "submit"; a.state = "stopping";
      stop(a); notify(); return true;
    },
    cancel() { return active ? discard(active, "cancelled") : false; },
    disconnect() { if (active) discard(active, "disconnected"); },
    dispose() { if (active) discard(active, "disposed"); disposed = true; notify(); },
  };
}
