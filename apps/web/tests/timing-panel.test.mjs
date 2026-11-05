import assert from "node:assert/strict";
import { test } from "node:test";
import { setupTimingPanel } from "../src/playback/timing-panel.ts";

test("timing panel formats stages and clears missing values when the next turn starts", t => {
  class Element {
    children = [];
    textContent = "";
    setAttribute() {}
    append(...children) { this.children.push(...children); }
    set innerHTML(_) { this.nodes = { p: new Element(), dl: new Element() }; }
    querySelector(selector) { return this.nodes[selector]; }
  }
  const original = Object.getOwnPropertyDescriptor(globalThis, "document");
  Object.defineProperty(globalThis, "document", { configurable: true, value: { createElement: () => new Element() } });
  t.after(() => {
    if (original) Object.defineProperty(globalThis, "document", original);
    else delete globalThis.document;
  });
  let section;
  const render = setupTimingPanel({ before: node => { section = node; } });
  const snapshot = {
    sessionId: "s1", turnId: "t1", trigger: "user_speech", status: "completed",
    server: { stt_ms: 120, rag_first_text_ms: 250, tts_first_ms: 400 }, firstPlaybackMs: 850,
  };
  render(snapshot);
  const values = () => Object.fromEntries(section.nodes.dl.children.map(row => row.children.map(cell => cell.textContent)));
  assert.equal(values().STT, "0.120초");
  assert.equal(values()["RAG → 첫 텍스트"], "0.250초");
  assert.equal(values()["클라이언트 기준 → 첫 재생 시작"], "0.850초");
  assert.match(section.nodes.p.textContent, /음성 질문 · 재생 완료/);

  render({ sessionId: "s1", turnId: "t2", trigger: "auto_commentary", status: "running", server: {} });
  assert.ok(Object.values(values()).every(value => value === "—"));
  assert.match(section.nodes.p.textContent, /자동 해설 · 진행 중 · 서버 측정값 대기\/미지원 · 턴 t2/);
});
