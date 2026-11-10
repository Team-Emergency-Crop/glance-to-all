import type { TurnTimingSnapshot } from "./core-socket";
import { clearTimingHistory, loadTimingHistory, timingHistoryCsv, timingRecordKey } from "./timing-history.ts";
import type { SavedTurnTiming } from "./timing-history.ts";

const serverLabels = {
  stt_ms: "STT",
  rag_first_text_ms: "RAG → 첫 텍스트",
  first_phrase_ms: "첫 텍스트 → 첫 구절 준비",
  tts_first_ms: "첫 구절 TTS",
  tts_first_chunk_ms: "TTS 첫 청크",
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
    <div class="actions">
      <button type="button" data-timing-export disabled>측정 기록 CSV 다운로드</button>
      <button type="button" data-timing-clear disabled>저장 기록 비우기</button>
    </div>
    <p role="status" data-timing-history></p>
    <p class="note">완료·취소·오류·연결 종료된 턴을 이 브라우저에 자동 저장합니다. CSV의 시간 단위는 ms이며 미측정 값은 빈칸입니다.
    진행 중인 턴은 저장하지 않습니다. 브라우저 데이터 삭제 전 CSV를 내려받으세요.</p>
    <p class="note">RAG는 검색을 포함한 첫 텍스트까지의 시간입니다. TTS는 합성 호출의 대기 시간을 포함합니다.
    텍스트 생성과 합성은 겹쳐 진행되므로 각 시간을 단순 합산하지 않습니다. —는 미실행·아직 결과 없음·이전 Core 버전입니다.</p>
    <p class="note">클라이언트 기준은 질문의 PCM·종료 제출 시점, 자동 해설은 턴 시작 수신 시점입니다.
    서버와 클라이언트는 각각의 시계로 측정합니다. 재생 시작은 오디오 시계 기준 추정값이며 VAD 말끝 대기·이미지 인식·Bluetooth 소리 도착 시간은 포함하지 않습니다.</p>`;
  const status = section.querySelector("p")!;
  const details = section.querySelector("dl")!;
  const historyStatus = section.querySelector<HTMLElement>("[data-timing-history]")!;
  const exportButton = section.querySelector<HTMLButtonElement>("[data-timing-export]")!;
  const clearButton = section.querySelector<HTMLButtonElement>("[data-timing-clear]")!;
  const records = new Map<string, SavedTurnTiming>();
  const pending = new Set<string>();
  const errorText = (error: unknown) => error instanceof Error ? error.message : String(error);
  const updateHistoryStatus = (error?: unknown) => {
    historyStatus.textContent = error
      ? `기록 ${records.size}개 · 브라우저 저장/복원 실패: ${errorText(error)}. 현재 메모리의 기록은 CSV로 내려받을 수 있습니다.`
      : `기록 ${records.size}개 · 브라우저 자동 저장 · 새로고침 후 복원됩니다.`;
    exportButton.disabled = records.size === 0;
    clearButton.disabled = records.size === 0 && !error;
  };
  const restore = () => {
    for (const record of loadTimingHistory(window.localStorage)) {
      if (!records.has(timingRecordKey(record))) records.set(timingRecordKey(record), record);
    }
  };
  try {
    restore();
    updateHistoryStatus();
  } catch (error) {
    updateHistoryStatus(error);
  }
  exportButton.onclick = () => {
    let restoreError: unknown;
    try {
      restore();
    } catch (error) {
      restoreError = error;
    }
    try {
      const ordered = [...records.values()].sort((a, b) => a.savedAt.localeCompare(b.savedAt));
      const url = URL.createObjectURL(new Blob([timingHistoryCsv(ordered)], { type: "text/csv;charset=utf-8" }));
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = `turn-timings-${new Date().toISOString().replace(/[:.]/g, "-")}.csv`;
      document.body.append(anchor);
      anchor.click();
      anchor.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 10_000);
      if (restoreError) updateHistoryStatus(restoreError);
    } catch (error) {
      historyStatus.textContent = `CSV 다운로드 실패: ${errorText(error)}`;
    }
  };
  clearButton.onclick = () => {
    try {
      clearTimingHistory(window.localStorage);
      records.clear();
      pending.clear();
      updateHistoryStatus();
    } catch (error) {
      updateHistoryStatus(error);
    }
  };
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
    if (snapshot.status !== "running") {
      const record: SavedTurnTiming = {
        ...snapshot, server: { ...snapshot.server }, savedAt: new Date().toISOString(), page: window.location.pathname,
      };
      const key = timingRecordKey(record);
      records.set(key, record);
      pending.add(key);
      try {
        for (const pendingKey of pending) {
          window.localStorage.setItem(pendingKey, JSON.stringify(records.get(pendingKey)));
          pending.delete(pendingKey);
        }
        updateHistoryStatus();
      } catch (error) {
        updateHistoryStatus(error);
      }
    }
  };
}
