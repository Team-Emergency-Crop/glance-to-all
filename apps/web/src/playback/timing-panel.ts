import type { TurnTimingSnapshot } from "./core-socket";

const serverLabels = {
  stt_ms: "STT",
  rag_first_text_ms: "RAG → 첫 텍스트",
  first_phrase_ms: "첫 텍스트 → 첫 구절 준비",
  tts_first_ms: "첫 구절 TTS",
  tts_ms: "TTS 합성 누적",
  server_first_audio_ms: "서버 처리 시작 → 첫 WAV 준비",
  server_elapsed_ms: "서버 처리 경과",
};
const clientLabels = {
  firstAudioMs: "클라이언트 기준 → 첫 WAV 수신",
  firstPlaybackMs: "클라이언트 기준 → 첫 재생 시작",
  receiveToPlayMs: "첫 WAV 수신 → 재생 시작",
};
const states = { running: "진행 중", completed: "재생 완료", cancelled: "취소", error: "오류", disconnected: "연결 종료" };

export function setupTimingPanel(anchor: HTMLElement): (snapshot: TurnTimingSnapshot) => void {
  const section = document.createElement("section");
  section.setAttribute("aria-labelledby", "turn-timing-heading");
  section.innerHTML = `<h2 id="turn-timing-heading">최근 턴 응답 시간 · 개발용</h2>
    <p role="status">아직 측정한 턴이 없습니다.</p>
    <dl class="device-details"></dl>
    <p class="note">RAG는 검색을 포함한 첫 텍스트까지의 시간입니다. TTS는 합성 호출의 대기 시간을 포함합니다.
    텍스트 생성과 합성은 겹쳐 진행되므로 각 시간을 단순 합산하지 않습니다. —는 미실행·아직 결과 없음·이전 Core 버전입니다.</p>
    <p class="note">클라이언트 기준은 질문의 PCM·종료 제출 시점, 자동 해설은 턴 시작 수신 시점입니다.
    서버와 클라이언트는 각각의 시계로 측정합니다. VAD 말끝 대기·이미지 인식·Bluetooth 소리 도착 시간은 포함하지 않습니다.</p>`;
  const status = section.querySelector("p")!;
  const details = section.querySelector("dl")!;
  const cells = new Map<string, HTMLElement>();
  for (const [key, label] of Object.entries({ ...serverLabels, ...clientLabels })) {
    const row = document.createElement("div");
    const title = document.createElement("dt");
    const value = document.createElement("dd");
    title.textContent = label;
    value.textContent = "—";
    row.append(title, value);
    details.append(row);
    cells.set(key, value);
  }
  anchor.before(section);
  return snapshot => {
    const trigger = snapshot.trigger === "user_speech" ? "음성 질문" : "자동 해설";
    const serverNotice = Object.keys(snapshot.server).length ? "" : " · 서버 측정값 대기/미지원";
    status.textContent = `${trigger} · ${states[snapshot.status]}${serverNotice} · 턴 ${snapshot.turnId}`;
    for (const [key, cell] of cells) {
      const value = key in serverLabels
        ? snapshot.server[key as keyof typeof serverLabels]
        : snapshot[key as keyof typeof clientLabels];
      cell.textContent = value === undefined ? "—" : `${(value / 1000).toFixed(3)}초`;
    }
  };
}
