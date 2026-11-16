// 센서 기록 패널(개발용)입니다. 라벨 버튼으로 지금 동작(걷기·둘러보기·주시·지나가며 보기)을 표시하고 CSV로 내려받습니다.
import { SENSOR_LABELS, SENSOR_LABEL_TEXT, SensorLog } from "./sensor-log.ts";
import type { SensorLabel } from "./sensor-log.ts";

export interface SensorLogPanel {
  log: SensorLog;
  /** 지금 눌려 있는 라벨입니다. 기록 행마다 함께 저장합니다. */
  readonly label: SensorLabel;
  /** 행 수 표시를 갱신합니다. 샘플마다 부르지 말고 주기적으로 부릅니다. */
  refresh(): void;
}

export function setupSensorLogPanel(anchor: HTMLElement): SensorLogPanel {
  const log = new SensorLog();
  let label: SensorLabel = "none";
  const section = document.createElement("section");
  section.setAttribute("aria-labelledby", "sensor-log-heading");
  section.innerHTML = `<h2 id="sensor-log-heading">센서 기록 · 라벨 · 개발용</h2>
    <p class="note">주시 판정 임계값을 실측으로 정하기 위한 기록입니다. 지금 하고 있는 동작의 버튼을 누른 채 움직이면
    가속도·자이로 원시값과 판정 결과가 라벨과 함께 저장됩니다. 메모리에만 두므로 페이지를 떠나기 전에 내려받으세요.</p>
    <div class="actions" role="group" aria-label="동작 라벨" data-sensor-labels></div>
    <p role="status" data-sensor-status>기록 0행</p>
    <div class="actions">
      <button type="button" data-sensor-export disabled>센서 기록 CSV 다운로드</button>
      <button type="button" data-sensor-clear disabled>센서 기록 비우기</button>
    </div>`;
  const labelGroup = section.querySelector<HTMLElement>("[data-sensor-labels]")!;
  const status = section.querySelector<HTMLElement>("[data-sensor-status]")!;
  const exportButton = section.querySelector<HTMLButtonElement>("[data-sensor-export]")!;
  const clearButton = section.querySelector<HTMLButtonElement>("[data-sensor-clear]")!;
  const buttons = new Map<SensorLabel, HTMLButtonElement>();
  for (const item of SENSOR_LABELS) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = SENSOR_LABEL_TEXT[item];
    button.setAttribute("aria-pressed", String(item === label));
    button.onclick = () => {
      label = item;
      for (const [key, other] of buttons) other.setAttribute("aria-pressed", String(key === item));
    };
    buttons.set(item, button);
    labelGroup.append(button);
  }
  const refresh = () => {
    status.textContent = `기록 ${log.size.toLocaleString("ko-KR")}행`
      + (log.dropped > 0 ? ` · 용량 초과로 오래된 ${log.dropped.toLocaleString("ko-KR")}행 버림` : "")
      + ` · 라벨 ${SENSOR_LABEL_TEXT[label]}`;
    exportButton.disabled = log.size === 0;
    clearButton.disabled = log.size === 0;
  };
  exportButton.onclick = () => {
    try {
      const url = URL.createObjectURL(new Blob([log.csv()], { type: "text/csv;charset=utf-8" }));
      const link = document.createElement("a");
      link.href = url;
      link.download = `sensor-log-${new Date().toISOString().replace(/[:.]/g, "-")}.csv`;
      document.body.append(link);
      link.click();
      link.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 10_000);
    } catch (error) {
      status.textContent = `CSV 다운로드 실패: ${error instanceof Error ? error.message : String(error)}`;
    }
  };
  clearButton.onclick = () => {
    log.clear();
    refresh();
  };
  anchor.before(section);
  return {
    log,
    get label() {
      return label;
    },
    refresh,
  };
}
