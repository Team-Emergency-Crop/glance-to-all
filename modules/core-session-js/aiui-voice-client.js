import { createCoreSession } from "./core-session.js";
import { createTurnMetrics } from "./turn-metrics.js";
import { createRecognitionInput } from "../audio-input-js/recognition-input.js";
import { createButtonSpeechInput } from "../audio-input-js/button-speech-input.js";
import { createCoreAudioOutput } from "../audio-output-js/core-audio-output.js";
import { ACK_CUE_SAMPLE_RATE, ackCuePcm } from "../audio-output-js/ack-cue.js";

/**
 * Composition used by the AIUI page and PC integration test; Core owns the single session.
 * ackCue plays a local "네," for a user question (never for an empty one or auto commentary):
 *   "answer" (or true) when the first answer audio arrives, so the answer follows the cue and the
 *   short-first-chunk stall of streamed TTS falls inside it; "tap" at the submitting tap.
 * holdFirstMs holds each turn's first answer chunk until the next one (see core-audio-output) instead of a cue.
 * earlySubmit (aiui_stt) sends final+interim text at the second tap instead of waiting for the final result.
 */
export function createAiuiVoiceClient({
  url, inputMode = "aiui_stt", recorder, createRecognition, createSocket, createContext,
  createUtteranceId = () => crypto.randomUUID(), now,
  includeTranscript = false, onRecord, onChange = () => {}, onTranscript, onError,
  setTimer, clearTimer, ackCue = false, earlySubmit = false, holdFirstMs = 0, stableMs = 250,
}) {
  if (!["aiui_stt", "core_stt"].includes(inputMode)) throw new TypeError("Unknown input mode");
  let session;
  // Each finished record also goes to Core (turn records page) when the server supports it.
  const record = r => {
    if (session) session.sendClientMetrics(r);
    if (onRecord) onRecord(r);
  };
  // Experiment conditions travel with every record so results can be split per condition.
  const flags = { early_submit: earlySubmit ? 1 : 0, ack_cue: ackCue === "tap" ? 2 : ackCue ? 1 : 0, hold_first_ms: holdFirstMs, stable_ms: stableMs };
  const metrics = createTurnMetrics({ now, inputMode, includeTranscript, onRecord: record, flags });
  const observe = event => metrics.observe(event);
  const ackMode = ackCue === "tap" ? "tap" : ackCue ? "answer" : null;
  let userTurn = null; // { turnId, utteranceId } of the latest user question turn
  const output = createCoreAudioOutput({ createContext, holdFirstMs, setTimer, clearTimer,
    onMetric: event => {
      // Runs before the chunk is scheduled, so the cue starts first and the answer is queued after it.
      if (ackMode === "answer" && event.type === "audio_received" && event.index === 0
        && userTurn && event.turnId === userTurn.turnId) playAck(userTurn.utteranceId, event.sessionId);
      observe(event);
    },
    sendEvent: (event, ref) => session.sendEvent(event, ref),
    onChange: state => onChange({ part: "output", ...state }),
  });
  session = createCoreSession({ url, output, createSocket, onTranscript, onError,
    setTimer, clearTimer,
    onMetric: event => {
      if (event.type === "turn_start") {
        userTurn = event.trigger === "user_speech" && event.utteranceId ? { turnId: event.turnId, utteranceId: event.utteranceId } : null;
      }
      observe(event);
    },
    onChange: state => onChange({ part: "session", ...state }),
  });
  let cueFor = null;
  function playAck(utteranceId, sessionId = session.getConnection()?.sessionId) {
    if (!ackMode || !utteranceId || cueFor === utteranceId) return;
    const leadMs = output.playCue(ackCuePcm(), ACK_CUE_SAMPLE_RATE);
    if (leadMs === null) return;
    cueFor = utteranceId;
    observe({ type: "cue_scheduled", sessionId, utteranceId, leadMs });
  }
  const change = state => {
    session.observeInput(state);
    if (ackMode === "tap" && state.state === "idle" && state.outcome === "submitted") playAck(state.utteranceId);
    if (inputMode === "core_stt") {
      const connection = session.getConnection();
      const event = { sessionId: connection?.sessionId, utteranceId: state.utteranceId };
      if (state.state === "recording") observe({ ...event, type: "recognition_ready" });
      if (state.state === "idle" && state.outcome) {
        observe({ ...event, type: state.outcome === "submitted" ? "input_submitted" : "input_discarded",
          reason: state.error?.includes("deadline") ? "input_timeout" : state.error ? "input_error" : "cancelled" });
      }
    }
    onChange({ part: "input", ...state });
  };
  const inputOptions = {
    getConnection: session.getConnection, createUtteranceId, onChange: change, setTimer, clearTimer,
    stopPlayback(id) {
      if (inputMode === "core_stt") observe({ type: "input_start", sessionId: session.getConnection()?.sessionId, utteranceId: id });
      session.beginUtterance(id);
    },
  };
  const input = inputMode === "aiui_stt"
    ? createRecognitionInput({ ...inputOptions, createRecognition, onMetric: observe,
      interimResults: earlySubmit, earlySubmit, stableMs,
      isSupported: () => session.snapshot().capabilities.text_input === true })
    : createButtonSpeechInput({ ...inputOptions, recorder });
  session.attachInput(input);
  return {
    session, input, output, metrics,
    connect: session.connect, prepare: output.prepare,
    tap() {
      const state = input.snapshot().state;
      if (state === "idle") return input.start();
      if (["starting", "recording", "recognized"].includes(state)) {
        const { utteranceId, text } = input.snapshot();
        if (inputMode === "core_stt") observe({ type: "input_stop", sessionId: session.getConnection()?.sessionId, utteranceId });
        const submitted = input.submit();
        // Speech already recognized: acknowledge at the tap instead of after the final result.
        if (ackMode === "tap" && submitted && typeof text === "string" && text.trim()) playAck(utteranceId);
        return submitted;
      }
      return false;
    },
    cancel: input.cancel, stop: output.stopByUser,
    disconnect: session.disconnect,
    exportMetrics: metrics.jsonl,
    dispose() { input.dispose(); session.dispose(); return output.dispose(); },
  };
}
