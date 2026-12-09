export const SERVER_TIMING_KEYS = ["stt_ms", "rag_first_text_ms", "first_phrase_ms", "tts_first_ms",
  "tts_first_chunk_ms", "tts_ms", "server_first_audio_ms", "server_elapsed_ms"];
const finite = n => typeof n === "number" && Number.isFinite(n) && n >= 0;
// An aim older than this is not the one that started an auto commentary.
const AIM_MAX_AGE_MS = 30000;
const copy = value => JSON.parse(JSON.stringify(value));

/** One clock for client intervals; server durations are copied, never subtracted from client time. */
export function createTurnMetrics({
  now, inputMode = "aiui_stt",
  includeTranscript = false, onRecord = () => {}, limit = 200, flags = {},
} = {}) {
  if (!Number.isInteger(limit) || limit < 1) throw new TypeError("Positive history limit required");
  const clientClock = now ? "injected_ms" : typeof globalThis.performance?.now === "function" ? "performance.now" : "Date.now";
  const clock = now ?? (clientClock === "performance.now" ? () => globalThis.performance.now() : () => Date.now());
  const history = [];
  let evicted = 0, lastAim = null;
  // Perceived commentary start: the aim that recognized the artwork → first scheduled answer sound.
  const aimFits = (aim, r, at) => aim && aim.sessionId === r.session_id && at - aim.seenAt <= AIM_MAX_AGE_MS
    && (!aim.artworkId || !r.artwork_id || aim.artworkId === r.artwork_id);
  function find(e) {
    for (let i = history.length - 1; i >= 0; i--) {
      const r = history[i];
      if (r.session_id === e.sessionId && ((e.turnId && r.turn_id === e.turnId)
        || (e.utteranceId && r.client_utterance_id === e.utteranceId))) return r;
    }
  }
  function create(e, at) {
    if (history.length === limit) { history.shift(); evicted++; }
    const r = { schema: "glance.audio-turn.v1", session_id: e.sessionId,
      client_utterance_id: e.utteranceId ?? null, turn_id: e.turnId ?? null,
      input_mode: e.trigger === "auto_commentary" ? "none" : inputMode,
      trigger: e.trigger ?? "user_speech", artwork_id: e.artworkId ?? null,
      status: "pending", reason: null, client: {}, server: {}, marks: { started: at },
      received_count: 0, underrun_count: 0, history_evicted_before: evicted, client_clock: clientClock,
      flags: { ...flags } };
    if (includeTranscript) r.transcript = "";
    history.push(r); return r;
  }
  function terminal(r, status, reason = null) {
    if (r.status !== "pending") return;
    r.status = status; r.reason = reason;
    const interval = (name, a, b) => {
      if (finite(r.marks[a]) && finite(r.marks[b]) && r.marks[b] >= r.marks[a]) r.client[name] = +(r.marks[b] - r.marks[a]).toFixed(3);
    };
    interval("input_ready_ms", "started", "ready");
    interval("input_to_submit_ms", "started", "submitted");
    interval("stop_to_submit_ms", "stopped", "submitted");
    interval("submit_to_first_audio_ms", "submitted", "firstAudio");
    interval("submit_to_first_schedule_ms", "submitted", "firstSchedule");
    interval("receive_to_first_schedule_ms", "firstAudio", "firstSchedule");
    interval("stop_to_cue_ms", "stopped", "cue");
    interval("turn_to_first_audio_ms", "started", "firstAudio");
    interval("aim_to_first_schedule_ms", "aim", "firstSchedule");
    interval("total_ms", "started", "ended");
    try { onRecord(copy(r)); } catch { console.error("Turn metric sink failed; record retained in history"); }
  }
  return {
    observe(e) {
      const at = clock();
      if (!finite(at) || !e?.sessionId) return;
      if (e.type === "session_disconnected") {
        for (const r of history) if (r.session_id === e.sessionId && r.status === "pending") {
          r.marks.ended = at; terminal(r, "disconnected");
        }
        return;
      }
      if (e.type === "aim_recognized") {
        // The page reports how long ago the current aim began (its own clock); convert to this clock now.
        if (!finite(e.sinceAimMs) || e.sinceAimMs > AIM_MAX_AGE_MS) return;
        lastAim = { sessionId: e.sessionId, artworkId: e.artworkId ?? null, start: at - e.sinceAimMs, seenAt: at };
        // Core may announce the auto commentary before this frame's response reaches the page.
        for (let i = history.length - 1; i >= 0; i--) {
          const r = history[i];
          if (r.status === "pending" && r.trigger === "auto_commentary" && r.marks.aim === undefined && aimFits(lastAim, r, at)) {
            r.marks.aim = lastAim.start; break;
          }
        }
        return;
      }
      let r = find(e);
      if (!r && (e.type === "input_start" || e.type === "turn_start")) r = create(e, at);
      if (!r || r.status !== "pending") return;
      if (e.type === "turn_start") {
        r.turn_id = e.turnId; r.trigger = e.trigger; r.artwork_id = e.artworkId ?? null;
        if (r.trigger === "auto_commentary" && aimFits(lastAim, r, at)) r.marks.aim ??= lastAim.start;
      }
      for (const key of SERVER_TIMING_KEYS) if (finite(e.server?.[key])) r.server[key] = e.server[key];
      if (e.type === "transcript" && includeTranscript && typeof e.text === "string") r.transcript = e.text.slice(0, 1000);
      if (e.type === "recognition_ready") r.marks.ready ??= at;
      if (e.type === "input_stop") r.marks.stopped ??= at;
      if (e.type === "recognition_end") r.marks.recognitionEnd ??= at;
      if (e.type === "input_submitted") {
        r.marks.submitted ??= at;
        if (includeTranscript && typeof e.text === "string") r.transcript = e.text.slice(0, 1000);
      }
      if (e.type === "audio_received") {
        r.marks.firstAudio ??= at;
        if (finite(r.marks.lastAudio)) r.client.max_audio_gap_ms = Math.max(r.client.max_audio_gap_ms ?? 0, at - r.marks.lastAudio);
        r.marks.lastAudio = at; r.received_count++;
      }
      if (e.type === "audio_scheduled" && finite(e.leadMs)) r.marks.firstSchedule ??= at + e.leadMs;
      if (e.type === "cue_scheduled" && finite(e.leadMs)) r.marks.cue ??= at + e.leadMs;
      if (finite(e.underrunCount)) r.underrun_count = e.underrunCount;
      if (e.type === "input_discarded") {
        r.marks.ended = at;
        terminal(r, e.reason?.includes("timeout") ? "timed_out"
          : ["recognition_error", "start_error", "text_too_long", "input_error"].includes(e.reason) ? "error" : "discarded", e.reason);
      }
      const endings = { output_completed: "completed", output_cancelled: "cancelled", output_error: "error", turn_cancel: "cancelled", turn_error: "error" };
      if (endings[e.type]) { r.marks.ended = at; terminal(r, endings[e.type], e.reason ?? null); }
    },
    records() { return copy(history); },
    evictedCount() { return evicted; },
    jsonl() { return history.filter(r => r.status !== "pending").map(r => JSON.stringify(r)).join("\n") + "\n"; },
  };
}
