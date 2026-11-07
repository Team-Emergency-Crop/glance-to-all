// 프레임 전송 시간 기록입니다. 브라우저 localStorage에 저장하고 CSV로 내보냅니다. (turn-timing과 같은 방식)
import { csvCell } from "../playback/timing-history.ts";
import type { UploadResult } from "./frame-uploader.ts";

const STORAGE_PREFIX = "glance.frame-timing.v1:";
const STATUSES = ["sent", "rejected", "failed", "discarded"] as const;
const TRIGGERS = ["still", "manual"] as const;
const DURATION_KEYS = ["selectMs", "encodeMs", "uploadMs", "visionMs"] as const;

export interface FrameTimingRecord {
  savedAt: string;
  page: string;
  sessionId: string;
  frameSeq: number;
  /** still: 정지 감지 후 버스트, manual: 수동 전송(베스트 선정 없음) */
  trigger: (typeof TRIGGERS)[number];
  status: (typeof STATUSES)[number];
  httpStatus: number | null;
  /** RECOGNIZED·UNCERTAIN·UNKNOWN·NO_ARTWORK (접두어 RECOGNITION_OUTCOME_ 제거) */
  outcome: string | null;
  artworkId: string | null;
  jpegBytes: number;
  /** 버스트 첫 장 캡처 시작 → 베스트 프레임 선정 (장 사이 대기 포함) */
  selectMs?: number;
  /** 베스트 프레임 → 전송용 JPEG 인코딩 */
  encodeMs?: number;
  /** 웹 요청 시작 → Core 응답 본문 수신 (웹↔Core 전송 + Core↔Vision 왕복 포함) */
  uploadMs?: number;
  /** Core 측정: Vision gRPC 요청 전송 시작 → 응답 도착 (전송·Vision 처리 포함) */
  visionMs?: number;
}

export interface FrameCapture {
  sessionId: string;
  trigger: FrameTimingRecord["trigger"];
  jpegBytes: number;
  selectMs?: number;
  encodeMs?: number;
}

/** 전송 결과를 기록으로 바꿉니다. 보내지 않은 결과(skipped)는 null입니다. */
export function frameTimingRecord(capture: FrameCapture, result: UploadResult, page: string,
  now = new Date()): FrameTimingRecord | null {
  if (result.status === "skipped") return null;
  const body = result.status === "sent" && result.body && typeof result.body === "object"
    ? result.body as { outcome?: unknown; selected_artwork?: { artwork_id?: unknown } } : null;
  const outcome = typeof body?.outcome === "string" ? body.outcome.replace(/^RECOGNITION_OUTCOME_/, "") : null;
  const artworkId = body?.selected_artwork?.artwork_id;
  const record: FrameTimingRecord = {
    savedAt: now.toISOString(), page, sessionId: capture.sessionId, frameSeq: result.seq,
    trigger: capture.trigger, status: result.status,
    httpStatus: result.status === "sent" ? 200 : result.status === "rejected" ? result.httpStatus : null,
    outcome, artworkId: typeof artworkId === "string" && artworkId ? artworkId : null,
    jpegBytes: capture.jpegBytes,
  };
  const durations = {
    selectMs: capture.selectMs, encodeMs: capture.encodeMs,
    uploadMs: "uploadMs" in result ? result.uploadMs : undefined,
    visionMs: "visionMs" in result ? result.visionMs : undefined,
  };
  for (const key of DURATION_KEYS) if (durations[key] !== undefined) record[key] = durations[key];
  return record;
}

export function frameTimingKey(record: Pick<FrameTimingRecord, "sessionId" | "frameSeq">): string {
  return STORAGE_PREFIX + JSON.stringify([record.sessionId, record.frameSeq]);
}

function validRecord(value: unknown): value is FrameTimingRecord {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const record = value as Record<string, unknown>;
  const text = (item: unknown, max = 128) => typeof item === "string" && item.length > 0 && item.length <= max;
  const count = (item: unknown) => Number.isInteger(item) && (item as number) >= 0;
  const duration = (item: unknown) => item === undefined
    || (typeof item === "number" && Number.isFinite(item) && item >= 0);
  return text(record.sessionId) && count(record.frameSeq) && count(record.jpegBytes)
    && TRIGGERS.includes(record.trigger as FrameTimingRecord["trigger"])
    && STATUSES.includes(record.status as FrameTimingRecord["status"])
    && (record.httpStatus === null || count(record.httpStatus))
    && (record.outcome === null || text(record.outcome, 64))
    && (record.artworkId === null || text(record.artworkId))
    && typeof record.savedAt === "string" && Number.isFinite(Date.parse(record.savedAt))
    && typeof record.page === "string" && record.page.length <= 256
    && DURATION_KEYS.every((key) => duration(record[key]));
}

export function loadFrameTimings(storage: Storage): FrameTimingRecord[] {
  const records: FrameTimingRecord[] = [];
  for (let i = 0; i < storage.length; i++) {
    const key = storage.key(i);
    if (!key?.startsWith(STORAGE_PREFIX)) continue;
    const text = storage.getItem(key);
    if (text === null) continue;
    const record: unknown = JSON.parse(text);
    if (!validRecord(record) || frameTimingKey(record) !== key) {
      throw new Error("저장된 프레임 시간 기록의 형식이 올바르지 않습니다.");
    }
    records.push(record);
  }
  return records.sort((a, b) => a.savedAt.localeCompare(b.savedAt));
}

export function clearFrameTimings(storage: Storage): void {
  for (let i = storage.length - 1; i >= 0; i--) {
    const key = storage.key(i);
    if (key?.startsWith(STORAGE_PREFIX)) storage.removeItem(key);
  }
}

export function frameTimingCsv(records: FrameTimingRecord[]): string {
  const header = ["saved_at", "page", "session_id", "frame_seq", "trigger", "status", "http_status", "outcome",
    "artwork_id", "jpeg_bytes", "select_ms", "encode_ms", "upload_ms", "core_vision_ms"];
  const round = (value: number | undefined) => (value === undefined ? undefined : Math.round(value * 10) / 10);
  const rows = records.map((record) => [record.savedAt, record.page, record.sessionId, record.frameSeq,
    record.trigger, record.status, record.httpStatus, record.outcome, record.artworkId, record.jpegBytes,
    ...DURATION_KEYS.map((key) => round(record[key]))]);
  return "﻿" + [header, ...rows].map((row) => row.map(csvCell).join(",")).join("\r\n") + "\r\n";
}
