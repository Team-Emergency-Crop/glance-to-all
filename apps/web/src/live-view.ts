// 실시간 지연 시간 페이지의 표시 계산. DOM에 의존하지 않는다.

export interface LiveTurn {
  turn_id: string;
  trigger: string;
  artwork: { id: string; title: string; image: string } | null;
  text: string;
  chunks: number;
  timings: Record<string, number>;
  status: string | null;
}

export interface LiveSnapshot {
  session_id: string | null;
  turn: LiveTurn | null;
}

const BARS = [
  ["rag_first_text_ms", "RAG 첫 텍스트"],
  ["first_phrase_ms", "첫 구절 완성"],
  ["tts_first_chunk_ms", "TTS 첫 조각"],
  ["server_first_audio_ms", "서버 첫 음성 송신 (턴 시작부터 누적)"],
] as const;
const STT_BAR = ["stt_ms", "음성 인식(Core STT)"] as const;

const TIMING_LABELS: Record<string, string> = {
  ...Object.fromEntries([...BARS, STT_BAR]),
  tts_first_ms: "TTS 첫 구절 합성",
  tts_ms: "TTS 합성 누적",
  server_elapsed_ms: "서버 경과 시간",
  stt_wait_ms: "발화 종료 후 전사 대기",
  stt_drafts: "미리 시작한 STT 수",
  stt_drafts_wasted: "버린 STT 수",
};
// Core가 timings에 함께 싣지만 시간이 아니라 횟수인 값이다.
const COUNT_KEYS = new Set(["stt_drafts", "stt_drafts_wasted"]);
// 초 단위 소수 한 자리에서 0.0초가 되는 범위.
const NEAR_ZERO_MS = 50;
const PREPARED_KEYS = new Set(["rag_first_text_ms", "first_phrase_ms"]);

export const timingLabel = (key: string): string => Object.hasOwn(TIMING_LABELS, key) ? TIMING_LABELS[key] : key;

export const timingValue = (key: string, value: number): string => COUNT_KEYS.has(key) ? `${value}회` : `${value} ms`;

export const secondsLabel = (ms: number): string => `${(ms / 1000).toFixed(1)}초`;

/** 눈금이 5칸 이하가 되는 가로축. 최소 범위는 1초다. */
export function timeAxis(values: readonly number[]): { max: number; ticks: { ms: number; label: string }[] } {
  const longest = Math.max(1000, ...values);
  let unit = 100;
  let step = 0;
  while (!step) {
    step = [2, 5, 10].map(factor => factor * unit).find(size => longest <= size * 5) ?? 0;
    unit *= 10;
  }
  const count = Math.ceil(longest / step);
  return {
    max: count * step,
    ticks: Array.from({ length: count + 1 }, (_, index) => ({ ms: index * step, label: `${index * step / 1000}초` })),
  };
}

export const barPercent = (value: number, max: number): number => Math.min(100, Math.max(0, value / max * 100));

export interface Bar { key: string; label: string; ms: number | null; text: string }

/** 각 지표는 서로 독립이다. 구간 값과 누적 값을 더하지 않는다. */
export function timingBars(timings: Record<string, number>, trigger: string): Bar[] {
  const shown = Number.isFinite(timings.stt_ms) ? [...BARS, STT_BAR] : BARS;
  return shown.map(([key, label]) => {
    const ms = Number.isFinite(timings[key]) ? timings[key] : null;
    if (ms === null) return { key, label, ms, text: "측정 중" };
    const prepared = trigger === "auto_commentary" && PREPARED_KEYS.has(key) && ms < NEAR_ZERO_MS;
    return { key, label, ms, text: secondsLabel(ms) + (prepared ? " (준비된 원고)" : "") };
  });
}

export function statusLabel(status: string | null): string {
  if (status === null) return "진행 중";
  return ({ completed: "완료", cancelled: "취소됨", error: "오류" } as Record<string, string>)[status] ?? status;
}

export function triggerLabel(trigger: string): string {
  return ({ user_speech: "사용자 질문", auto_commentary: "자동 해설", fixed_notice: "고정 안내" } as Record<string, string>)[trigger]
    ?? trigger;
}
