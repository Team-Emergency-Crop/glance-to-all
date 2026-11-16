// 프레임 전송 시간 패널(개발용)입니다. 최근 프레임 값을 보여 주고 기록을 저장·CSV로 내보냅니다.
import {
  clearFrameTimings, endToEndMs, frameTimingCsv, frameTimingKey, frameTimingRecord, loadFrameTimings,
} from "./frame-timing-history.ts";
import type { FrameCapture, FrameTimingRecord } from "./frame-timing-history.ts";
import type { UploadResult } from "./frame-uploader.ts";

// 경로 순서대로 보여 줍니다: 폰(선정·인코딩) → 폰↔Core → Core → Core↔Vision → Vision 단계.
const labels = {
  aimHoldMs: "조준 시작 → 전송 시작",
  selectMs: "창 시작 → 베스트 프레임 선정",
  frameAgeMs: "프레임 촬영 → 전송 시작",
  encodeMs: "베스트 프레임 → JPEG 인코딩",
  uploadMs: "웹 전송 시작 → Core 응답 수신",
  coreMs: "Core 요청 수신 → 응답 직전",
  visionMs: "Core → Vision → Core (gRPC 왕복)",
  visionDecodeMs: "Vision · JPEG 디코드",
  visionDetectMs: "Vision · S2 검출",
  visionEmbedMs: "Vision · S3 크롭 + S5 검색",
  visionDecideMs: "Vision · S6 판정",
  visionTotalMs: "Vision · 전체",
} as const;

export function setupFrameTimingPanel(anchor: HTMLElement): (capture: FrameCapture, result: UploadResult) => void {
  const section = document.createElement("section");
  section.setAttribute("aria-labelledby", "frame-timing-heading");
  section.innerHTML = `<h2 id="frame-timing-heading">최근 프레임 인식 시간 · 개발용</h2>
    <p role="status">아직 전송한 프레임이 없습니다.</p>
    <p role="status" data-frame-e2e></p>
    <dl class="device-details"></dl>
    <div class="actions">
      <button type="button" data-frame-export disabled>프레임 기록 CSV 다운로드</button>
      <button type="button" data-frame-clear disabled>저장 기록 비우기</button>
    </div>
    <p role="status" data-frame-history></p>
    <p class="note">보낸 프레임마다 이 브라우저에 자동 저장합니다. CSV의 시간 단위는 ms이며 미측정 값은 빈칸입니다.
    주시 캡처(aim)는 창 안에서 가장 선명한 1장을 고르고, 수동 전송은 선정 단계가 없습니다.</p>
    <p class="note">Core·Vision 값은 각자의 시계로 잰 값입니다. "웹 전송 − Core" = 폰↔Core 네트워크,
    "Core − gRPC 왕복" = Core 내부 처리, "gRPC 왕복 − Vision 전체" = Core↔Vision 전송입니다.</p>`;
  const status = section.querySelector("p")!;
  const e2e = section.querySelector<HTMLElement>("[data-frame-e2e]")!;
  const details = section.querySelector("dl")!;
  const historyStatus = section.querySelector<HTMLElement>("[data-frame-history]")!;
  const exportButton = section.querySelector<HTMLButtonElement>("[data-frame-export]")!;
  const clearButton = section.querySelector<HTMLButtonElement>("[data-frame-clear]")!;
  const records = new Map<string, FrameTimingRecord>();
  const errorText = (error: unknown) => (error instanceof Error ? error.message : String(error));
  const updateHistoryStatus = (error?: unknown) => {
    historyStatus.textContent = error
      ? `기록 ${records.size}개 · 브라우저 저장/복원 실패: ${errorText(error)}. 현재 메모리의 기록은 CSV로 내려받을 수 있습니다.`
      : `기록 ${records.size}개 · 브라우저 자동 저장 · 새로고침 후 복원됩니다.`;
    exportButton.disabled = records.size === 0;
    clearButton.disabled = records.size === 0 && !error;
  };
  try {
    for (const record of loadFrameTimings(window.localStorage)) records.set(frameTimingKey(record), record);
    updateHistoryStatus();
  } catch (error) {
    updateHistoryStatus(error);
  }
  exportButton.onclick = () => {
    try {
      const ordered = [...records.values()].sort((a, b) => a.savedAt.localeCompare(b.savedAt));
      const url = URL.createObjectURL(new Blob([frameTimingCsv(ordered)], { type: "text/csv;charset=utf-8" }));
      const link = document.createElement("a");
      link.href = url;
      link.download = `frame-timings-${new Date().toISOString().replace(/[:.]/g, "-")}.csv`;
      document.body.append(link);
      link.click();
      link.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 10_000);
    } catch (error) {
      historyStatus.textContent = `CSV 다운로드 실패: ${errorText(error)}`;
    }
  };
  clearButton.onclick = () => {
    try {
      clearFrameTimings(window.localStorage);
      records.clear();
      updateHistoryStatus();
    } catch (error) {
      updateHistoryStatus(error);
    }
  };
  const cells = new Map<keyof typeof labels, HTMLElement>();
  for (const [key, label] of Object.entries(labels) as [keyof typeof labels, string][]) {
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
  const triggerLabels = { still: "정지 캡처", aim: "주시 캡처", manual: "수동 전송" } as const;
  return (capture, result) => {
    const record = frameTimingRecord(capture, result, window.location.pathname);
    if (!record) return;
    const outcome = record.outcome ?? (record.httpStatus ? `HTTP ${record.httpStatus}` : record.status);
    status.textContent = `프레임 #${record.frameSeq} · ${triggerLabels[capture.trigger]} · ${outcome}`
      + (record.artworkId ? ` · ${record.artworkId}` : "")
      + (record.state ? ` · ${record.state}` : "")
      + (record.aimDeg !== undefined ? ` · 조준 ${record.aimDeg.toFixed(1)}°` : "")
      + (record.walkStd !== undefined ? ` · 걸음 ${record.walkStd.toFixed(2)} m/s²` : "");
    const total = endToEndMs(record);
    e2e.textContent = total === undefined ? "" : `촬영 → artwork_id 수신 ${(total / 1000).toFixed(3)}초`;
    for (const [key, cell] of cells) {
      const value = record[key];
      cell.textContent = value === undefined ? "—" : `${(value / 1000).toFixed(3)}초`;
    }
    const key = frameTimingKey(record);
    records.set(key, record);
    try {
      window.localStorage.setItem(key, JSON.stringify(record));
      updateHistoryStatus();
    } catch (error) {
      updateHistoryStatus(error);
    }
  };
}
