// 센서 원시값·판정·라벨 기록입니다. 주시 판정 임계값을 실측으로 정하려고 모읍니다. 브라우저 API에 의존하지 않습니다.
// 메모리에만 두고 CSV로 내려받습니다. (60Hz 기준 maxRows=120000은 약 33분)
import { csvCell } from "../playback/timing-history.ts";
import type { AttentionState } from "./attention.ts";

export const SENSOR_LABELS = ["none", "walking", "browsing", "viewing", "passing"] as const;
export type SensorLabel = (typeof SENSOR_LABELS)[number];
export const SENSOR_LABEL_TEXT: Record<SensorLabel, string> = {
  none: "라벨 없음", walking: "걷기", browsing: "둘러보기", viewing: "주시", passing: "지나가며 보기",
};

export interface SensorRow {
  /** performance.now() 기준 ms입니다. 프레임 기록의 시계와 같습니다. */
  t: number;
  /** Date.now() ms. 프레임 CSV의 saved_at과 맞출 때 씁니다. */
  wall: number;
  /** 중력 포함 가속도(m/s²). 없으면 null입니다. */
  ax: number | null;
  ay: number | null;
  az: number | null;
  /** 회전 속도(deg/s). DeviceMotion 원시 단위 그대로입니다. */
  alpha: number | null;
  beta: number | null;
  gamma: number | null;
  state: AttentionState | null;
  aimDeg: number | null;
  walkStd: number | null;
  /** 흔들림 판정의 회전 속도 RMS(rad/s)입니다. */
  rms: number | null;
  label: SensorLabel;
  /** 이 샘플 직후 보낸 프레임의 frame_seq입니다. 없으면 null입니다. */
  sentSeq: number | null;
}

export class SensorLog {
  #rows: SensorRow[] = [];
  #dropped = 0;
  readonly maxRows: number;

  constructor(maxRows = 120_000) {
    if (!(maxRows >= 1)) throw new Error("maxRows는 1 이상이어야 합니다.");
    this.maxRows = maxRows;
  }

  get size(): number {
    return this.#rows.length;
  }

  /** 용량을 넘어 버린 오래된 행 수입니다. */
  get dropped(): number {
    return this.#dropped;
  }

  push(row: SensorRow) {
    this.#rows.push(row);
    if (this.#rows.length > this.maxRows) {
      this.#rows.shift();
      this.#dropped++;
    }
  }

  /** 가장 최근 행에 보낸 frame_seq를 표시합니다. 행이 없으면 아무것도 하지 않습니다. */
  markSent(seq: number) {
    const last = this.#rows[this.#rows.length - 1];
    if (last) last.sentSeq = seq;
  }

  clear() {
    this.#rows = [];
    this.#dropped = 0;
  }

  csv(): string {
    const header = ["t_ms", "wall_ms", "ax", "ay", "az", "alpha_dps", "beta_dps", "gamma_dps", "state", "aim_deg", "walk_std",
      "rms_rad_s", "label", "sent_seq"];
    const round = (value: number | null, digits: number) => (value === null || !Number.isFinite(value) ? undefined
      : Math.round(value * 10 ** digits) / 10 ** digits);
    const rows = this.#rows.map((row) => [round(row.t, 1), row.wall, round(row.ax, 3), round(row.ay, 3), round(row.az, 3),
      round(row.alpha, 2), round(row.beta, 2), round(row.gamma, 2), row.state ?? undefined, round(row.aimDeg, 2),
      round(row.walkStd, 3), round(row.rms, 4), row.label, row.sentSeq ?? undefined]);
    return "﻿" + [header, ...rows].map((row) => row.map(csvCell).join(",")).join("\r\n") + "\r\n";
  }
}
