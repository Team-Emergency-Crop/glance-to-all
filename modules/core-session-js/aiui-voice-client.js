import { createCoreSession } from "./core-session.js";
import { createTurnMetrics } from "./turn-metrics.js";
import { createRecognitionInput } from "../audio-input-js/recognition-input.js";
import { createButtonSpeechInput } from "../audio-input-js/button-speech-input.js";
import { createCoreAudioOutput } from "../audio-output-js/core-audio-output.js";

/** Composition used by the AIUI page and PC integration test; Core owns the single session. */
export function createAiuiVoiceClient({
  url, inputMode = "aiui_stt", recorder, createRecognition, createSocket, createContext,
  createUtteranceId = () => crypto.randomUUID(), now,
  includeTranscript = false, onRecord, onChange = () => {}, onTranscript, onError,
  setTimer, clearTimer,
}) {
  if (!["aiui_stt", "core_stt"].includes(inputMode)) throw new TypeError("Unknown input mode");
  let session;
  // Each finished record also goes to Core (turn records page) when the server supports it.
  const record = r => {
    if (session) session.sendClientMetrics(r);
    if (onRecord) onRecord(r);
  };
  const metrics = createTurnMetrics({ now, inputMode, includeTranscript, onRecord: record });
  const observe = event => metrics.observe(event);
  const output = createCoreAudioOutput({ createContext, onMetric: observe,
    sendEvent: (event, ref) => session.sendEvent(event, ref),
    onChange: state => onChange({ part: "output", ...state }),
  });
  session = createCoreSession({ url, output, createSocket, onTranscript, onError,
    setTimer, clearTimer, onMetric: observe,
    onChange: state => onChange({ part: "session", ...state }),
  });
  const change = state => {
    session.observeInput(state);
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
        if (inputMode === "core_stt") observe({ type: "input_stop", sessionId: session.getConnection()?.sessionId,
          utteranceId: input.snapshot().utteranceId });
        return input.submit();
      }
      return false;
    },
    cancel: input.cancel, stop: output.stopByUser,
    disconnect: session.disconnect,
    exportMetrics: metrics.jsonl,
    dispose() { input.dispose(); session.dispose(); return output.dispose(); },
  };
}
