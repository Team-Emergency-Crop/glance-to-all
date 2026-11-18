import { SERVER_TIMING_KEYS } from "./core-socket.ts";
import type { TurnTimingSnapshot } from "./core-socket.ts";

const STORAGE_PREFIX = "glance.turn-timing.v1:";
const CLIENT_TIMING_KEYS = ["firstAudioMs", "firstPlaybackMs", "receiveToPlayMs", "wavCount", "maxGapMs"] as const;
const TERMINAL_STATES = ["completed", "cancelled", "error", "disconnected"];

export interface SavedTurnTiming extends TurnTimingSnapshot {
  savedAt: string;
  page: string;
}

export function timingRecordKey(record: Pick<TurnTimingSnapshot, "sessionId" | "turnId">): string {
  return STORAGE_PREFIX + JSON.stringify([record.sessionId, record.turnId]);
}

function validRecord(value: unknown): value is SavedTurnTiming {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const record = value as Record<string, unknown>;
  const identifier = (id: unknown) => typeof id === "string" && id.length > 0 && id.length <= 128;
  if (!identifier(record.sessionId) || !identifier(record.turnId)
    || (record.artworkId !== null && !identifier(record.artworkId))
    || !TERMINAL_STATES.includes(record.status as string)
    || !["auto_commentary", "user_speech"].includes(record.trigger as string)
    || typeof record.savedAt !== "string" || !Number.isFinite(Date.parse(record.savedAt))
    || typeof record.page !== "string" || record.page.length > 256
    || !record.server || typeof record.server !== "object" || Array.isArray(record.server)) return false;
  const duration = (value: unknown) => value === undefined
    || (typeof value === "number" && Number.isFinite(value) && value >= 0);
  return SERVER_TIMING_KEYS.every(key => duration((record.server as Record<string, unknown>)[key]))
    && CLIENT_TIMING_KEYS.every(key => duration(record[key]));
}

export function loadTimingHistory(storage: Storage): SavedTurnTiming[] {
  const records: SavedTurnTiming[] = [];
  for (let i = 0; i < storage.length; i++) {
    const key = storage.key(i);
    if (!key?.startsWith(STORAGE_PREFIX)) continue;
    const text = storage.getItem(key);
    if (text === null) continue;
    const record: unknown = JSON.parse(text);
    if (!validRecord(record) || timingRecordKey(record) !== key) {
      throw new Error("저장된 턴 시간 기록의 형식이 올바르지 않습니다.");
    }
    records.push(record);
  }
  return records.sort((a, b) => a.savedAt.localeCompare(b.savedAt));
}

export function clearTimingHistory(storage: Storage): void {
  for (let i = storage.length - 1; i >= 0; i--) {
    const key = storage.key(i);
    if (key?.startsWith(STORAGE_PREFIX)) storage.removeItem(key);
  }
}

export function csvCell(value: string | number | null | undefined): string {
  let text = value == null ? "" : String(value);
  // CSV를 스프레드시트로 열 때 식별자나 경로가 수식으로 실행되지 않게 한다. 숫자(음수 포함)는 수식이 아니므로 그대로 둔다.
  if (typeof value !== "number" && /^[\s]*[=+\-@]|^[\t\r\n]/.test(text)) text = "'" + text;
  return '"' + text.replaceAll('"', '""') + '"';
}

export function timingHistoryCsv(records: SavedTurnTiming[]): string {
  const header = ["saved_at", "page", "session_id", "turn_id", "artwork_id", "trigger", "status",
    ...SERVER_TIMING_KEYS, "first_audio_ms", "first_playback_ms", "receive_to_play_ms",
    "wav_count", "max_gap_ms"];
  const rows = records.map(record => [record.savedAt, record.page, record.sessionId, record.turnId,
    record.artworkId, record.trigger, record.status,
    ...SERVER_TIMING_KEYS.map(key => record.server[key]), ...CLIENT_TIMING_KEYS.map(key => record[key])]);
  return "\uFEFF" + [header, ...rows].map(row => row.map(csvCell).join(",")).join("\r\n") + "\r\n";
}
