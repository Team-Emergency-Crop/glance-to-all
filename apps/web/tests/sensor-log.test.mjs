import assert from "node:assert/strict";
import { test } from "node:test";
import { SENSOR_LABELS, SensorLog } from "../src/capture/sensor-log.ts";

const row = (t, changes = {}) => ({
  t, wall: 1762473600000 + t, ax: 0.1234, ay: 9.81, az: 1, alpha: 0.5, beta: -12.346, gamma: 3,
  state: "AIMING", aimDeg: 1.234, walkStd: 0.4321, rms: 0.01234, label: "viewing", sentSeq: null, ...changes,
});

test("rows are kept in order, oldest dropped past capacity, and sent frames marked on the latest row", () => {
  const log = new SensorLog(3);
  for (const t of [0, 20, 40]) log.push(row(t));
  log.markSent(7);
  log.push(row(60, { ax: null, state: null, label: "none" }));
  assert.equal(log.size, 3);
  assert.equal(log.dropped, 1);
  const [header, first, , last] = log.csv().replace("﻿", "").trim().split("\r\n");
  assert.equal(header, '"t_ms","wall_ms","ax","ay","az","alpha_dps","beta_dps","gamma_dps","state","aim_deg","walk_std",'
    + '"rms_rad_s","label","sent_seq"');
  assert.equal(first, '"20","1762473600020","0.123","9.81","1","0.5","-12.35","3","AIMING","1.23","0.432","0.0123","viewing",""');
  assert.equal(last, '"60","1762473600060","","9.81","1","0.5","-12.35","3","","1.23","0.432","0.0123","none",""');
  assert.ok(log.csv().includes('"40",') && log.csv().includes(',"7"'));
  log.clear();
  assert.equal(log.size, 0);
  assert.equal(log.dropped, 0);
  assert.deepEqual([...SENSOR_LABELS], ["none", "walking", "browsing", "viewing", "passing"]);
  assert.throws(() => new SensorLog(0), /maxRows/);
});
