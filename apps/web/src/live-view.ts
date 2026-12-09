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

/** 마지막으로 작품을 인식한 안경 프레임. box는 화면 비율(0~1) 좌표의 YOLO 대상 박스다. */
export interface LiveFrame {
  version: number;
  artwork_id: string;
  title: string | null;
  box: { x1: number; y1: number; x2: number; y2: number; conf: number } | null;
  image: string;
}

export interface LiveSnapshot {
  session_id: string | null;
  turn: LiveTurn | null;
  frame?: LiveFrame | null;
}

/** 사진 위에 겹칠 박스 위치(%). 범위를 벗어난 값은 사진 안으로 자른다. */
export function boxPercent(box: NonNullable<LiveFrame["box"]>): { left: number; top: number; width: number; height: number } {
  const clip = (value: number) => Math.min(100, Math.max(0, value * 100));
  const left = clip(box.x1), top = clip(box.y1);
  return { left, top, width: Math.max(0, clip(box.x2) - left), height: Math.max(0, clip(box.y2) - top) };
}

/** 박스 위 이름표: 작품명과 검출 신뢰도. */
export function frameLabel(frame: LiveFrame): string {
  const name = frame.title || frame.artwork_id;
  return frame.box ? `${name} · ${frame.box.conf.toFixed(2)}` : name;
}

// 대표 지표는 파트별 묶음으로 보여 준다. 묶음 제목이 파트를 알려 주므로 막대 이름에는 파트를 붙이지 않는다.
const VISION_BARS = [
  ["v_detect", "인식(작품 검출)"],
  ["v_embed", "검색(대상 선택·크롭·임베딩·DB 검색)"],
] as const;
const RAG_BARS = [
  ["rag_decision_ms", "Decision Model"],
  ["rag_rewrite_ms", "Query Rewriting"],
  ["rag_retrieval_ms", "Retrieval"],
  ["rag_generation_ms", "최종 해설 생성(TTS 대기 포함)"],
  ["rag_first_text_ms", "RAG 첫 텍스트"],
  ["first_phrase_ms", "첫 구절 완성"],
] as const;
const STT_BAR = ["stt_ms", "음성 인식(Core STT)"] as const;
const TTS_BAR = ["tts_first_chunk_ms", "TTS 첫 조각"] as const;
const SERVER_AUDIO_BAR = ["server_first_audio_ms", "서버 첫 음성 송신 (턴 시작부터 누적)"] as const;
// 안경 측정 값. parts가 둘이면 이어지는 두 구간이라 더한다.
interface GlassesBar { key: string; label: string; parts: readonly string[] }
const GLASSES_BARS: readonly GlassesBar[] = [
  { key: "stop_to_submit_ms", label: "질문 제출", parts: ["stop_to_submit_ms"] },
  { key: "submit_to_first_audio_ms", label: "제출 → 첫 음성 수신", parts: ["submit_to_first_audio_ms"] },
];
// 체감 시간: 사용자가 기다린 시간(안경 측정). 자동 해설은 작품을 인식한 주시부터, 질문은 두 번째 탭부터 첫 소리까지.
const PERCEIVED_AUTO: GlassesBar = { key: "aim_to_first_schedule_ms", label: "해설 시작: 작품 주시 → 첫 소리", parts: ["aim_to_first_schedule_ms"] };
const PERCEIVED_QUESTION: GlassesBar = {
  key: "tap_to_first_sound_ms", label: "질문: 두 번째 탭 → 첫 소리", parts: ["stop_to_submit_ms", "submit_to_first_schedule_ms"],
};

const TIMING_LABELS: Record<string, string> = {
  ...Object.fromEntries(VISION_BARS.map(([key, label]) => [key, `Vision · ${label}`])),
  ...Object.fromEntries(RAG_BARS.slice(0, 4).map(([key, label]) => [key, `RAG · ${label}`])),
  ...Object.fromEntries([...RAG_BARS.slice(4), STT_BAR, TTS_BAR, SERVER_AUDIO_BAR]),
  stop_to_submit_ms: "질문 제출(안경 측정)",
  submit_to_first_audio_ms: "제출 → 첫 음성 수신(안경 측정)",
  submit_to_first_schedule_ms: "제출 → 첫 재생 예약(안경 측정)",
  aim_to_first_schedule_ms: "체감 해설 시작: 작품 주시 → 첫 소리(안경 측정)",
  tts_first_ms: "TTS 첫 구절 합성",
  tts_ms: "TTS 합성 누적",
  server_elapsed_ms: "서버 경과 시간",
  stt_wait_ms: "발화 종료 후 전사 대기",
  stt_drafts: "미리 시작한 STT 수",
  stt_drafts_wasted: "버린 STT 수",
};
// Core가 timings에 함께 싣지만 시간이 아니라 횟수인 값이다.
const COUNT_KEYS = new Set(["stt_drafts", "stt_drafts_wasted"]);
// 이보다 짧은 텍스트 단계는 자동 해설의 준비된 원고에서 바로 나온 것이다.
const NEAR_ZERO_MS = 50;
const PREPARED_KEYS = new Set(["rag_first_text_ms", "first_phrase_ms"]);

export const timingLabel = (key: string): string => Object.hasOwn(TIMING_LABELS, key) ? TIMING_LABELS[key] : key;

export const timingValue = (key: string, value: number): string => COUNT_KEYS.has(key) ? `${value}회` : `${value} ms`;

export const secondsLabel = (ms: number): string => `${(ms / 1000).toFixed(3)}초`;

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
export interface BarGroup { key: "perceived" | "vision" | "rag" | "voice"; title: string; note: string; bars: Bar[] }

/** 파트별 대표 지표. 각 지표는 서로 독립이며 구간 값과 누적 값을 더하지 않는다(이어지는 안경 두 구간만 더한다). */
export function timingGroups(timings: Record<string, number>, trigger: string): BarGroup[] {
  const measured = (key: string): number | null => Number.isFinite(timings[key]) ? timings[key] : null;
  const bar = (key: string, label: string, ms = measured(key)): Bar => {
    if (ms === null) return { key, label, ms, text: "측정 중" };
    const prepared = trigger === "auto_commentary" && PREPARED_KEYS.has(key) && ms < NEAR_ZERO_MS;
    return { key, label, ms, text: secondsLabel(ms) + (prepared ? " (준비된 원고)" : "") };
  };
  const glasses = ({ key, label, parts }: GlassesBar): Bar => {
    const values = parts.map(measured);
    return bar(key, label, values.includes(null) ? null : values.reduce<number>((sum, value) => sum + value!, 0));
  };
  const auto = trigger === "auto_commentary";
  const voice = [
    ...(measured("stt_ms") === null ? [] : [bar(...STT_BAR)]),
    bar(...TTS_BAR),
    // 자동 해설은 질문을 제출하지 않는다.
    ...GLASSES_BARS.map(item => auto ? { key: item.key, label: item.label, ms: null, text: "해당 없음" } : glasses(item)),
    bar(...SERVER_AUDIO_BAR),
  ];
  return [
    { key: "perceived", title: "체감 시간", bars: [glasses(auto ? PERCEIVED_AUTO : PERCEIVED_QUESTION)],
      note: auto ? "안경 측정 · 재생이 끝난 뒤 표시 · 고개를 멈춘 뒤 주시로 판정되기까지(최대 1초)는 빠져 있음"
        : "안경 측정 · 재생이 끝난 뒤 표시" },
    { key: "vision", title: "Vision", note: trigger === "user_speech" ? "질문 직전에 본 프레임 기준" : "작품을 인식한 프레임 기준",
      bars: VISION_BARS.map(([key, label]) => bar(key, label)) },
    { key: "rag", title: "RAG", note: "", bars: RAG_BARS.map(([key, label]) => bar(key, label)) },
    { key: "voice", title: "Voice", note: auto ? "" : "질문 제출·첫 음성 수신은 안경 측정(재생이 끝난 뒤 표시)", bars: voice },
  ];
}

/** 모든 묶음의 막대를 순서대로 이은 목록. */
export const timingBars = (timings: Record<string, number>, trigger: string): Bar[] =>
  timingGroups(timings, trigger).flatMap(group => group.bars);

export function statusLabel(status: string | null): string {
  if (status === null) return "진행 중";
  return ({ completed: "완료", cancelled: "취소됨", error: "오류" } as Record<string, string>)[status] ?? status;
}

export function triggerLabel(trigger: string): string {
  return ({ user_speech: "사용자 질문", auto_commentary: "자동 해설", fixed_notice: "고정 안내" } as Record<string, string>)[trigger]
    ?? trigger;
}
