// 프레임 전송 시간 기록입니다. 브라우저 localStorage에 저장하고 CSV로 내보냅니다. (turn-timing과 같은 방식)
import { csvCell } from "../playback/timing-history.ts";
import type { UploadResult } from "./frame-uploader.ts";
import { VISION_STAGES } from "./frame-uploader.ts";
import type { AttentionState } from "./attention.ts";

const STORAGE_PREFIX = "glance.frame-timing.v1:";
const STATUSES = ["sent", "rejected", "failed", "discarded"] as const;
// still: 예전 정지 캡처(버스트), aim: 주시 판정 창에서 고른 프레임, manual: 수동 전송(선정 없음)
const TRIGGERS = ["still", "aim", "manual"] as const;
const STATES = ["WALKING", "SCANNING", "AIMING"] as const;
const DURATION_KEYS = [
  "aimHoldMs", "selectMs", "frameAgeMs", "encodeMs", "uploadMs", "coreMs", "visionMs",
  "visionDecodeMs", "visionDetectMs", "visionEmbedMs", "visionDecideMs", "visionTotalMs",
] as const;
const NUMBER_KEYS = ["aimDeg", "walkStd", "considered", "score"] as const;

export interface FrameTimingRecord {
  savedAt: string;
  page: string;
  sessionId: string;
  frameSeq: number;
  trigger: (typeof TRIGGERS)[number];
  status: (typeof STATUSES)[number];
  httpStatus: number | null;
  /** RECOGNIZED·UNCERTAIN·UNKNOWN·NO_ARTWORK (접두어 RECOGNITION_OUTCOME_ 제거) */
  outcome: string | null;
  artworkId: string | null;
  jpegBytes: number;
  /** 보낼 때의 주시 판정 상태입니다. 센서가 없으면 생략합니다. */
  state?: (typeof STATES)[number];
  /** 보낼 때의 조준 창 순 이동 각도(deg)·걸음 흔들림(m/s²)입니다. */
  aimDeg?: number;
  walkStd?: number;
  /** 이 창에서 점수를 매긴 프레임 수입니다. */
  considered?: number;
  /** 고른 프레임의 점수(선명도 × 눈부심 계수 × 흔들림 계수)입니다. 최소 점수 기준을 정할 때 씁니다. */
  score?: number;
  /** 직전 조준을 이어간 창(첫 짧은 창 생략)이면 true입니다. */
  resumed?: boolean;
  /** 조준 시작 → 전송 시작. 첫 프레임이면 AIMING 진입 대기 시간이 들어 있습니다. */
  aimHoldMs?: number;
  /** 창 시작 → 베스트 프레임 확정 (still: 버스트 첫 장 → 선정, 장 사이 대기 포함) */
  selectMs?: number;
  /** 선정된 프레임을 찍은 시각 → 전송 시작 */
  frameAgeMs?: number;
  /** 베스트 프레임 → 전송용 JPEG 인코딩 */
  encodeMs?: number;
  /** 웹 요청 시작 → Core 응답 본문 수신 (웹↔Core 전송 + Core 처리 포함) */
  uploadMs?: number;
  /** Core 측정: 요청 수신 → 응답 직전 (검증·Vision 왕복·작품 상태 갱신 포함) */
  coreMs?: number;
  /** Core 측정: Vision gRPC 요청 전송 시작 → 응답 도착 (전송·Vision 처리 포함) */
  visionMs?: number;
  /** Vision 측정: 단계별 처리 시간 */
  visionDecodeMs?: number;
  visionDetectMs?: number;
  visionEmbedMs?: number;
  visionDecideMs?: number;
  visionTotalMs?: number;
}

export interface FrameCapture {
  sessionId: string;
  trigger: FrameTimingRecord["trigger"];
  jpegBytes: number;
  state?: FrameTimingRecord["state"];
  aimDeg?: number;
  walkStd?: number;
  considered?: number;
  score?: number;
  resumed?: boolean;
  aimHoldMs?: number;
  selectMs?: number;
  frameAgeMs?: number;
  encodeMs?: number;
}

const STAGE_KEYS = {
  decode: "visionDecodeMs", detect: "visionDetectMs", embed: "visionEmbedMs", decide: "visionDecideMs", total: "visionTotalMs",
} as const;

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
  if (capture.state !== undefined) record.state = capture.state;
  if (capture.resumed !== undefined) record.resumed = capture.resumed;
  const stages = "visionStages" in result ? result.visionStages : undefined;
  const values: Partial<Record<(typeof DURATION_KEYS)[number] | (typeof NUMBER_KEYS)[number], number | undefined>> = {
    aimDeg: capture.aimDeg, walkStd: capture.walkStd, considered: capture.considered, score: capture.score,
    aimHoldMs: capture.aimHoldMs, selectMs: capture.selectMs, frameAgeMs: capture.frameAgeMs, encodeMs: capture.encodeMs,
    uploadMs: "uploadMs" in result ? result.uploadMs : undefined,
    coreMs: "coreMs" in result ? result.coreMs : undefined,
    visionMs: "visionMs" in result ? result.visionMs : undefined,
  };
  for (const stage of VISION_STAGES) values[STAGE_KEYS[stage]] = stages?.[stage];
  for (const key of [...NUMBER_KEYS, ...DURATION_KEYS]) {
    const value = values[key];
    if (value !== undefined && Number.isFinite(value)) record[key] = value;
  }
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
    && (record.state === undefined || STATES.includes(record.state as (typeof STATES)[number]))
    && (record.resumed === undefined || typeof record.resumed === "boolean")
    && (record.httpStatus === null || count(record.httpStatus))
    && (record.outcome === null || text(record.outcome, 64))
    && (record.artworkId === null || text(record.artworkId))
    && typeof record.savedAt === "string" && Number.isFinite(Date.parse(record.savedAt))
    && typeof record.page === "string" && record.page.length <= 256
    && [...NUMBER_KEYS, ...DURATION_KEYS].every((key) => duration(record[key]));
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

/** 촬영 → artwork_id 수신까지(폰 시계). 셋 중 하나라도 없으면 undefined입니다. */
export function endToEndMs(record: FrameTimingRecord): number | undefined {
  if (record.frameAgeMs === undefined || record.encodeMs === undefined || record.uploadMs === undefined) return undefined;
  return record.frameAgeMs + record.encodeMs + record.uploadMs;
}

export function frameTimingCsv(records: FrameTimingRecord[]): string {
  const header = ["saved_at", "page", "session_id", "frame_seq", "trigger", "status", "http_status", "outcome",
    "artwork_id", "jpeg_bytes", "state", "aim_deg", "walk_std", "considered", "score", "resumed", "aim_hold_ms",
    "select_ms", "frame_age_ms",
    "encode_ms", "upload_ms", "core_ms", "core_vision_ms", "vision_decode_ms", "vision_detect_ms", "vision_embed_ms",
    "vision_decide_ms", "vision_total_ms", "e2e_ms"];
  const round = (value: number | undefined, digits = 1) => (value === undefined ? undefined
    : Math.round(value * 10 ** digits) / 10 ** digits);
  const rows = records.map((record) => [record.savedAt, record.page, record.sessionId, record.frameSeq,
    record.trigger, record.status, record.httpStatus, record.outcome, record.artworkId, record.jpegBytes,
    record.state, round(record.aimDeg, 2), round(record.walkStd, 3), record.considered, round(record.score),
    record.resumed === undefined ? undefined : record.resumed ? 1 : 0,
    ...DURATION_KEYS.map((key) => round(record[key])), round(endToEndMs(record))]);
  return "﻿" + [header, ...rows].map((row) => row.map(csvCell).join(",")).join("\r\n") + "\r\n";
}
