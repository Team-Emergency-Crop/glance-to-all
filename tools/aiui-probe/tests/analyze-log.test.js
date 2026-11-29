import assert from "node:assert/strict";
import { test } from "node:test";
import fs from "node:fs";
import { execFileSync, spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { analyzeRun, formatReport, judge, parseLines, splitRuns } from "../analyze-log.mjs";

// PC 리허설(가짜 AIUI 런타임 + 흉내 서버)에서 나온 실제 로그. 가짜 런타임에는 onInterruptionBegin·onstatechange가 없다.
const fixture = fileURLToPath(new URL("./fixtures/rehearsal-probe-log.jsonl", import.meta.url));
const script = fileURLToPath(new URL("../analyze-log.mjs", import.meta.url));
const records = () => parseLines(fs.readFileSync(fixture, "utf8"));
function edit(change) {
  return records().map(r => {
    const copy = JSON.parse(JSON.stringify(r));
    if (copy.kind === "log" && copy.data) change(copy.data);
    return copy;
  });
}
const verdictOf = recs => judge(analyzeRun(splitRuns(recs)[0]));

test("rehearsal log: every step passes and missing runtime APIs become must-fix items", () => {
  const runs = splitRuns(records());
  assert.equal(runs.length, 1);
  const run = analyzeRun(runs[0]);
  for (const id of ["S1", "S2", "S3", "S4", "S5", "S6"]) assert.equal(run.steps[id].status, "ok", id);
  assert.equal(run.sent.playbackEnd, 3);
  assert.deepEqual(run.sent.aborts.map(a => [a.outcome, a.reason]), [["stopped", "user_stop"]]);
  assert.equal(run.server.received.speech_end, 2);
  assert.equal(run.server.uploads.length, 3);
  const v = judge(run);
  assert.equal(v.mustFix.length, 2);
  assert.match(v.mustFix[0], /onInterruptionBegin/);
  assert.match(v.mustFix[1], /onstatechange/);
  assert.ok(v.decide.some(d => d.includes("ArrowRight")));
  assert.ok(v.ok.some(o => o.includes("최신 문법")));
});

test("a device that has every API and a silent mic during playback leaves only decisions", () => {
  const v = verdictOf(edit(d => {
    if (d.type === "api-check") {
      d.recorder = d.recorder.replace("onInterruptionBegin:undefined", "onInterruptionBegin:function");
      d.onstatechange = true;
    }
    if (d.type === "step-result" && d.step === "S5") d.zeroFrames = d.frames;
  }));
  assert.deepEqual(v.mustFix, []);
  assert.ok(v.decide.some(d => d.includes("전부 0") && d.includes("탭 방식 확정")));
});

test("module load failure, failed round trip, slow resample and odd recording rate are reported", () => {
  const v = verdictOf(edit(d => {
    if (d.type === "api-check") { d.syntaxOk = 0; d.resample1sMs = 45; d.randomUUID = "undefined"; }
    if (d.type === "step-result" && d.step === "S1") d.result = "no-barge";
    if (d.type === "input" && d.step === "S1") d.audioMs = d.wallMs * 2;
  }));
  assert.ok(v.mustFix.some(m => m.includes("esbuild")));
  assert.ok(v.mustFix.some(m => m.includes("1단계")));
  assert.ok(v.mustFix.some(m => m.includes("randomUUID")));
  assert.ok(v.decide.some(d => d.includes("45 ms")));
  assert.ok(v.decide.some(d => d.includes("16 kHz가 아닐 수")));
});

test("runs are split per page launch and unfinished steps are labelled", () => {
  const first = records();
  const second = records().filter(r => !(r.kind === "log" && r.data && ["step-result", "done"].includes(r.data.type) && r.data.step !== "S1"));
  const runs = splitRuns(first.concat(second));
  assert.equal(runs.length, 2);
  const run = analyzeRun(runs[1]);
  assert.equal(run.steps.S1.status, "ok");
  assert.equal(run.steps.S2.status, "incomplete");
  assert.ok(judge(run).decide.includes("마지막 단계까지 가지 않음"));
  assert.match(formatReport(run, 1, 2), /실행 2\/2/);
});

test("a run without api-check is a must-fix, and a log without probe runs is an error", () => {
  assert.match(judge(analyzeRun([]))["mustFix"][0], /api-check가 없음/);
  const other = parseLines('{"kind":"log","data":{"step":"VO1"}}\nnot json\n');
  assert.deepEqual(splitRuns(other), []);
});

test("CLI prints the report, JSON, and rejects a missing run", () => {
  assert.match(execFileSync(process.execPath, [script, fixture], { encoding: "utf8" }), /## 판정/);
  const json = JSON.parse(execFileSync(process.execPath, [script, fixture, "--json"], { encoding: "utf8" }));
  assert.equal(json.verdict.mustFix.length, 2);
  assert.equal(spawnSync(process.execPath, [script, fixture, "--run", "3"]).status, 2);
});
