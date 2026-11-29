#!/usr/bin/env node
// GTA Audio Probe 1의 흉내 서버 로그(probe-log.jsonl)를 실행(run) 단위로 나눠 판정 보고서를 만든다.
// 사용: node tools/aiui-probe/analyze-log.mjs <probe-log.jsonl> [--run N] [--json]
import fs from "node:fs";
import { fileURLToPath } from "node:url";

export const PROBE = "gta-audio-1";
const STEPS = ["S1", "S2", "S3", "S4", "S5", "S6"];
const STEP_NAMES = { S1: "질문 왕복", S2: "자동 해설·끊김 재개", S3: "끼어들기", S4: "재생 중단", S5: "재생 중 녹음", S6: "조작 기록" };
const RECORDER_METHODS = ["start", "stop", "onFrameRecorded", "onStop", "onError", "onInterruptionBegin"];
const DOUBLE_TAP_MS = 400;
const SLOW_RESAMPLE_MS = 30;

export function parseLines(text) {
  const records = [];
  for (const line of text.split(/\r?\n/)) {
    if (!line.trim()) continue;
    try { records.push(JSON.parse(line)); } catch { /* 깨진 줄은 건너뛴다 */ }
  }
  return records;
}

/** 페이지를 열 때마다 api-check가 한 번 온다. 그 지점에서 실행을 나눈다. */
export function splitRuns(records) {
  const runs = [];
  let current = null;
  for (const record of records) {
    const data = record.kind === "log" ? record.data : null;
    if (data && data.probe === PROBE && data.type === "api-check") {
      current = [];
      runs.push(current);
    }
    if (current) current.push(record);
  }
  return runs;
}

function parseRecorder(text) {
  const methods = {};
  for (const part of String(text || "").split(" ")) {
    const [name, type] = part.split(":");
    if (name) methods[name] = type;
  }
  return methods;
}

function keySummary(keys, wakeups) {
  const byCode = {};
  for (const key of keys) {
    const code = String(key.code);
    const entry = byCode[code] || (byCode[code] = { down: 0, up: 0, repeat: 0 });
    if (key.phase === "up") entry.up += 1;
    else if (key.repeat) entry.repeat += 1;
    else entry.down += 1;
  }
  const enterDowns = keys.filter(k => k.phase !== "up" && !k.repeat && k.code === "Enter").map(k => k.t);
  let doubleTaps = 0;
  for (let i = 1; i < enterDowns.length; i += 1) if (enterDowns[i] - enterDowns[i - 1] <= DOUBLE_TAP_MS) { doubleTaps += 1; i += 1; }
  const wakeupKeywords = {};
  for (const w of wakeups) wakeupKeywords[String(w.keyword)] = (wakeupKeywords[String(w.keyword)] || 0) + 1;
  return { byCode, doubleTaps, wakeupKeywords };
}

export function analyzeRun(records) {
  const logs = records.filter(r => r.kind === "log" && r.data && r.data.probe === PROBE).map(r => r.data);
  const of = type => logs.filter(d => d.type === type);
  const api = of("api-check")[0] || null;
  const socket = of("socket-check")[0] || null;
  const steps = {};
  for (const id of STEPS) {
    const started = of("step-start").some(d => d.step === id);
    const results = of("step-result").filter(d => d.step === id);
    const last = results[results.length - 1] || null;
    steps[id] = { status: last ? last.result : started ? "incomplete" : "not-reached", attempts: results.length, result: last };
  }
  const sent = of("sent");
  const keys = of("key");
  const server = { received: {}, via: [...new Set(records.map(r => r.via).filter(Boolean))], uploads: [] };
  for (const r of records) {
    if (r.kind === "session-in" && r.type) server.received[r.type] = (server.received[r.type] || 0) + 1;
    if (r.kind === "upload") server.uploads.push({ saved: r.saved, bytes: r.bytes });
  }
  const s5 = steps.S5.result;
  return {
    api, socket, steps,
    recorder: api ? parseRecorder(api.recorder) : {},
    inputs: of("input"),
    sent: { playbackEnd: sent.filter(d => d.event === "playback_end").length, aborts: sent.filter(d => d.event === "playback_abort") },
    sentByStep: STEPS.reduce((acc, id) => { acc[id] = sent.filter(d => d.step === id).map(d => d.event); return acc; }, {}),
    turns: of("turn-done"),
    echo: s5 ? { frames: s5.frames, zeroFrames: s5.zeroFrames, maxDb: s5.maxDb, error: s5.error || s5.recError || null } : null,
    keys: keySummary(keys.filter(k => k.step === "S6"), of("wakeup").filter(w => w.step === "S6")),
    allKeys: keySummary(keys, of("wakeup")),
    errors: of("error").concat(of("setup-error")),
    hides: of("lifecycle").filter(d => d.event === "hide").length,
    done: of("done").length > 0,
    server,
  };
}

/** 반드시 고칠 것 / 결정할 것 / 문제없음으로 나눈다. 판단 근거는 노션 "구현 방식" 7절과 하위 실험 페이지 7절. */
export function judge(run) {
  const mustFix = [], decide = [], ok = [];
  const { api, socket, steps, recorder } = run;
  if (!api) {
    mustFix.push("api-check가 없음: 페이지가 실행되지 않았거나 PC 서버에 닿지 않음. 화면이 떴는지 먼저 확인");
    return { mustFix, decide, ok };
  }
  if (api.syntaxOk !== 1 || !/^function\/function\/function$/.test(String(api.modules))) {
    mustFix.push(`모듈 로드 실패(syntaxOk=${api.syntaxOk}, modules=${api.modules}): esbuild 번들(ES2017)로 교체`);
  } else ok.push("lib/ 파일 import와 최신 문법(?., ??, 객체 펼치기) 동작");
  const missing = RECORDER_METHODS.filter(m => recorder[m] && recorder[m] !== "function");
  if (missing.includes("onInterruptionBegin")) mustFix.push("RecorderManager.onInterruptionBegin 없음: 입력 모듈에서 선택 항목으로 바꿔야 실제 앱에서 질문 가능");
  const coreMissing = missing.filter(m => m !== "onInterruptionBegin");
  if (coreMissing.length) mustFix.push(`RecorderManager 필수 메서드 없음(${coreMissing.join(", ")}): 녹음기 어댑터 필요`);
  if (api.audioContextError) mustFix.push(`AudioContext 오류: ${api.audioContextError}`);
  else ok.push(`기본 AudioContext ${api.sampleRate} Hz`);
  if (api.onstatechange === false) mustFix.push("AudioContext.onstatechange 없음: 재생이 막힌 동안 상태 폴링 추가(7절 대체 ②)");
  else if (api.onstatechange === true) ok.push("onstatechange 있음");
  if (api.randomUUID !== "function") mustFix.push(`crypto.randomUUID 없음(${api.randomUUID}): 통합 앱에 대체 ID 생성기 주입`);
  if (api.TextDecoder !== "function") decide.push("TextDecoder 없음: ASCII 대체로 동작 중. Core 헤더에 비ASCII가 없으면 그대로 둠");
  if (typeof api.resample1sMs === "number") {
    if (api.resample1sMs >= SLOW_RESAMPLE_MS) decide.push(`리샘플 1초당 ${api.resample1sMs} ms: Core 음성 조각을 짧게 할지 검토`);
    else ok.push(`리샘플 1초당 ${api.resample1sMs} ms`);
  }
  if (socket) {
    if (String(socket.sendReturns).startsWith("throws")) mustFix.push(`WebSocket send가 예외: ${socket.sendReturns}`);
    else ok.push(`WebSocket send 반환 ${socket.sendReturns}, bufferedAmount ${socket.bufferedAmount}`);
  }
  const s1Input = run.inputs.find(i => i.step === "S1" && i.outcome === "submitted");
  if (steps.S1.status !== "ok") mustFix.push(`1단계 질문 왕복 실패(${steps.S1.status})`);
  else ok.push(`질문 왕복 성공, 제출→첫 음성 ${steps.S1.result.submittedToFirstAudioMs} ms(흉내 서버 기준)`);
  if (s1Input) {
    const ratio = s1Input.audioMs / Math.max(1, s1Input.wallMs);
    const note = `녹음 ${s1Input.byteLength} B = ${s1Input.audioMs} ms(실제 ${s1Input.wallMs} ms), 콜백 ${s1Input.frames}개 ${s1Input.frameBytesMin}~${s1Input.frameBytesMax} B, 간격 p50 ${s1Input.gapP50Ms} ms`;
    if (ratio > 1.3 || ratio < 0.4) decide.push(`${note}: 16 kHz가 아닐 수 있음. S1 PCM을 Audacity로 확인`);
    else ok.push(note);
  }
  if (run.sentByStep.S1.filter(e => e === "playback_end").length > 1) mustFix.push("1단계에서 playback_end가 두 번 이상 나감");
  if (steps.S2.status === "ok") ok.push(`버퍼 부족 뒤 재개(끊김 ${steps.S2.result.underruns}회)`);
  else mustFix.push(`2단계 자동 해설 재생 실패(${steps.S2.status})`);
  if (steps.S3.status === "ok") ok.push(`끼어들기 로컬 중단 ${steps.S3.result.bargeStopMs} ms`);
  else decide.push(`3단계 끼어들기 ${steps.S3.status}: 체크표와 함께 확인(missed면 조작이 늦었던 것)`);
  const abort = run.sent.aborts.find(a => a.step === "S4");
  if (steps.S4.status === "ok" && abort) decide.push(`재생 중단 키 후보: ${steps.S4.result.stopKey} → playback_abort(${abort.outcome}, ${abort.reason})`);
  else decide.push(`4단계 재생 중단 ${steps.S4.status}: 스와이프가 다른 키로 왔는지 6단계 키 표 확인`);
  if (run.echo) {
    const { frames, zeroFrames, maxDb } = run.echo;
    if (run.echo.error) decide.push(`5단계 오류: ${run.echo.error}`);
    else if (frames && zeroFrames === frames) decide.push("재생 중 마이크가 전부 0: 말로 끼어들기(B안) 보류, 탭 방식 확정");
    else decide.push(`재생 중 녹음 ${frames - zeroFrames}/${frames} 프레임에 소리(최대 ${maxDb} dB): S5 PCM에서 사람 말인지 스피커 소리인지 들어보기`);
  }
  const codes = Object.keys(run.keys.byCode);
  if (codes.length) decide.push(`6단계 키: ${codes.map(c => `${c}(${run.keys.byCode[c].down}/${run.keys.byCode[c].up}/${run.keys.byCode[c].repeat})`).join(", ")}, 두 번 탭 추정 ${run.keys.doubleTaps}회`);
  if (run.errors.length) decide.push(`오류 로그 ${run.errors.length}개: ${run.errors.map(e => e.message).join(" | ")}`);
  if (run.hides) decide.push(`실험 중 화면 숨김 ${run.hides}회`);
  if (!run.done) decide.push("마지막 단계까지 가지 않음");
  return { mustFix, decide, ok };
}

function table(rows) {
  return rows.map(r => `| ${r.join(" | ")} |`).join("\n");
}

export function formatReport(run, index, total) {
  const verdict = judge(run);
  const lines = [`# GTA Audio Probe 1 결과 (실행 ${index + 1}/${total})`, ""];
  lines.push("## 판정", "");
  for (const [title, items] of [["반드시 고칠 것", verdict.mustFix], ["결정할 것", verdict.decide], ["문제없음", verdict.ok]]) {
    lines.push(`### ${title}`, ...(items.length ? items.map(i => `- ${i}`) : ["- 없음"]), "");
  }
  lines.push("## 단계", "", table([["단계", "이름", "결과", "시도"], ["---", "---", "---", "---"],
    ...STEPS.map(id => [id, STEP_NAMES[id], run.steps[id].status, String(run.steps[id].attempts)])]), "");
  if (run.api) {
    lines.push("## 런타임 API", "", table([["항목", "값"], ["---", "---"],
      ...Object.keys(run.api).filter(k => !["type", "probe"].includes(k)).map(k => [k, String(run.api[k])])]), "");
  }
  const codes = Object.keys(run.allKeys.byCode);
  if (codes.length) {
    lines.push("## 키 이벤트(전체 실행)", "", table([["code", "누름", "뗌", "반복"], ["---", "---", "---", "---"],
      ...codes.map(c => [c, run.allKeys.byCode[c].down, run.allKeys.byCode[c].up, run.allKeys.byCode[c].repeat].map(String))]), "");
    const wake = Object.keys(run.allKeys.wakeupKeywords);
    if (wake.length) lines.push(`호출 이벤트: ${wake.map(k => `${k} ${run.allKeys.wakeupKeywords[k]}회`).join(", ")}`, "");
  }
  lines.push("## 서버가 받은 것", "",
    `- 접속 경로: ${run.server.via.join(", ") || "기록 없음"}`,
    `- 안경 → 서버 메시지: ${Object.keys(run.server.received).map(k => `${k} ${run.server.received[k]}`).join(", ") || "없음"}`,
    ...run.server.uploads.map(u => `- 녹음 파일: probe-server/${u.saved} (${u.bytes} B). Audacity Raw: Signed 16-bit, Little-endian, 1채널, 16000 Hz`), "");
  return lines.join("\n");
}

function main(argv) {
  const file = argv.find(a => !a.startsWith("--"));
  if (!file) {
    console.error("사용: node tools/aiui-probe/analyze-log.mjs <probe-log.jsonl> [--run N] [--json]");
    process.exit(2);
  }
  const runs = splitRuns(parseLines(fs.readFileSync(file, "utf8")));
  if (!runs.length) {
    console.error(`${PROBE} 실행 기록이 없습니다. 페이지가 열렸는지, PC_IP가 맞는지 확인하세요.`);
    process.exit(1);
  }
  const runArg = argv.indexOf("--run");
  const index = runArg >= 0 ? Number(argv[runArg + 1]) - 1 : runs.length - 1;
  if (!Number.isInteger(index) || index < 0 || index >= runs.length) {
    console.error(`--run은 1~${runs.length} 사이여야 합니다.`);
    process.exit(2);
  }
  const run = analyzeRun(runs[index]);
  if (argv.includes("--json")) console.log(JSON.stringify({ ...run, verdict: judge(run) }, null, 2));
  else console.log(formatReport(run, index, runs.length));
}

if (process.argv[1] && fileURLToPath(import.meta.url) === fs.realpathSync(process.argv[1])) main(process.argv.slice(2));
