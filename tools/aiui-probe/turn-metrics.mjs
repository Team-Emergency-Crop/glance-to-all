import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";
import { SERVER_TIMING_KEYS } from "../../modules/core-session-js/turn-metrics.js";

const CLIENT_KEYS = ["input_ready_ms", "input_to_submit_ms", "stop_to_submit_ms", "submit_to_first_audio_ms",
  "submit_to_first_schedule_ms", "receive_to_first_schedule_ms", "turn_to_first_audio_ms", "max_audio_gap_ms", "total_ms"];
const finite = n => typeof n === "number" && Number.isFinite(n) && n >= 0;
export function validateTurn(r) {
  const id = n => typeof n === "string" && n.length > 0 && n.length <= 128;
  const durations = (value, keys) => value && typeof value === "object" && !Array.isArray(value)
    && Object.entries(value).every(([k, n]) => keys.includes(k) && finite(n));
  if (!r || r.schema !== "glance.audio-turn.v1" || !id(r.session_id)
    || (r.turn_id !== null && !id(r.turn_id)) || (r.client_utterance_id !== null && !id(r.client_utterance_id))
    || (!r.turn_id && !r.client_utterance_id) || (r.artwork_id != null && !id(r.artwork_id))
    || !["aiui_stt", "core_stt", "none"].includes(r.input_mode)
    || !["user_speech", "auto_commentary"].includes(r.trigger)
    || !["completed", "cancelled", "error", "disconnected", "discarded", "timed_out"].includes(r.status)
    || !Number.isInteger(r.received_count) || r.received_count < 0
    || !Number.isInteger(r.underrun_count) || r.underrun_count < 0
    || !durations(r.client, CLIENT_KEYS) || !durations(r.server, SERVER_TIMING_KEYS)
    || (r.marks !== undefined && !durations(r.marks, ["started", "ready", "stopped", "recognitionEnd", "submitted", "firstAudio", "lastAudio", "firstSchedule", "ended"]))
    || (r.history_evicted_before !== undefined && (!Number.isSafeInteger(r.history_evicted_before) || r.history_evicted_before < 0))
    || (r.client_clock !== undefined && !["injected_ms", "performance.now", "Date.now"].includes(r.client_clock))
    || (r.transcript !== undefined && (typeof r.transcript !== "string" || r.transcript.length > 1000))
    || (r.reason != null && (typeof r.reason !== "string" || r.reason.length > 128))
    || !Object.keys(r).every(k => ["schema", "session_id", "client_utterance_id", "turn_id", "input_mode", "trigger",
      "artwork_id", "status", "reason", "client", "server", "marks", "received_count", "underrun_count", "history_evicted_before", "client_clock", "transcript"].includes(k))) {
    throw new Error("Invalid final audio-turn metric");
  }
  return r;
}
function percentiles(values) {
  values.sort((a, b) => a - b);
  return { n: values.length, p50: values.length ? values[Math.ceil(values.length * 0.5) - 1] : null,
    p95: values.length ? values[Math.ceil(values.length * 0.95) - 1] : null };
}
function distance(a, b) {
  let previous = Array.from({ length: b.length + 1 }, (_, i) => i);
  for (let i = 0; i < a.length; i++) {
    const next = [i + 1];
    for (let j = 0; j < b.length; j++) next.push(Math.min(next[j] + 1, previous[j + 1] + 1, previous[j] + (a[i] === b[j] ? 0 : 1)));
    previous = next;
  }
  return previous[b.length];
}
const normalize = s => s.normalize("NFC").trim().replace(/\s+/g, " ");
const referenceKey = r => JSON.stringify([r.session_id, r.client_utterance_id]);

export function summarizeTurns(records, references = []) {
  const unique = new Map(), groups = new Map();
  for (const r of records) {
    validateTurn(r);
    unique.set(JSON.stringify([r.session_id, r.turn_id ?? r.client_utterance_id]), r);
  }
  const labels = new Map();
  for (const r of references) {
    if (typeof r.session_id !== "string" || !r.session_id || typeof r.client_utterance_id !== "string" || !r.client_utterance_id) throw new Error("Reference IDs required");
    if (typeof r.text !== "string" || !normalize(r.text) || r.text.length > 1000) throw new Error("Reference text must contain 1–1000 characters");
    if (labels.has(referenceKey(r))) throw new Error("Duplicate reference ID");
    labels.set(referenceKey(r), r.text);
  }
  for (const r of unique.values()) {
    const key = `${r.input_mode}/${r.trigger}`;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(r);
  }
  return { records: unique.size, duplicates: records.length - unique.size,
    history_evictions: Math.max(0, ...records.map(r => r.history_evicted_before ?? 0)),
    percentile_method: "nearest-rank; client schedule is not acoustic onset",
    groups: [...groups.values()].map(rows => {
      const successful = rows.filter(r => r.status === "completed" && r.received_count > 0);
      const outcomes = {};
      for (const r of rows) outcomes[r.status] = (outcomes[r.status] ?? 0) + 1;
      const latency = {};
      for (const [source, keys] of [["client", CLIENT_KEYS], ["server", SERVER_TIMING_KEYS]]) {
        for (const key of keys) latency[source === "server" ? `server.${key}` : key] = percentiles(successful.map(r => r[source][key]).filter(finite));
      }
      let samples = 0, characterErrors = 0, characters = 0, wordErrors = 0, words = 0;
      for (const r of rows) {
        const expected = labels.get(referenceKey(r));
        if (expected === undefined || typeof r.transcript !== "string") continue;
        const a = normalize(expected), b = normalize(r.transcript);
        characterErrors += distance([...a.replaceAll(" ", "")], [...b.replaceAll(" ", "")]);
        characters += [...a.replaceAll(" ", "")].length;
        wordErrors += distance(a.split(" "), b ? b.split(" ") : []);
        words += a.split(" ").length; samples++;
      }
      return { input_mode: rows[0].input_mode, trigger: rows[0].trigger,
        client_clocks: [...new Set(rows.map(r => r.client_clock ?? "unknown"))], attempts: rows.length, outcomes,
        audio_successes: successful.length, audio_success_rate: successful.length / rows.length,
        underrun_turns: rows.filter(r => r.underrun_count > 0).length, latency,
        accuracy: { samples, cer: characters ? characterErrors / characters : null, wer: words ? wordErrors / words : null } };
    }) };
}

function cell(value) {
  let s = value == null ? "" : String(value);
  if (typeof value !== "number" && /^[\s]*[=+\-@]|^[\t\r\n]/.test(s)) s = "'" + s;
  return '"' + s.replaceAll('"', '""') + '"';
}
export function turnsCsv(records) {
  const header = ["session_id", "client_utterance_id", "turn_id", "input_mode", "trigger", "status", "reason",
    "received_count", "underrun_count", ...CLIENT_KEYS, ...SERVER_TIMING_KEYS.map(k => `server.${k}`)];
  const rows = records.map(r => {
    validateTurn(r);
    return [...header.slice(0, 9).map(k => r[k]), ...CLIENT_KEYS.map(k => r.client[k]), ...SERVER_TIMING_KEYS.map(k => r.server[k])];
  });
  return "\uFEFF" + [header, ...rows].map(row => row.map(cell).join(",")).join("\r\n") + "\r\n";
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    const args = process.argv.slice(2);
    if (!args[0]) throw new Error("Usage: node tools/aiui-probe/turn-metrics.mjs turns.jsonl [--csv] [--references references.json]");
    const records = readFileSync(args[0], "utf8").split(/\r?\n/).filter(s => s.trim()).map((s, i) => {
      try { return validateTurn(JSON.parse(s)); } catch { throw new Error(`Invalid record at line ${i + 1}`); }
    });
    const refIndex = args.indexOf("--references");
    const refs = refIndex < 0 ? [] : JSON.parse(readFileSync(args[refIndex + 1], "utf8"));
    process.stdout.write(args.includes("--csv") ? turnsCsv(records) : JSON.stringify(summarizeTurns(records, refs), null, 2) + "\n");
  } catch (error) { console.error(error.message); process.exitCode = 1; }
}
