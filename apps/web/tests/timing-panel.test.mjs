import assert from "node:assert/strict";
import { test } from "node:test";
import { setupTimingPanel } from "../src/playback/timing-panel.ts";
import { loadTimingHistory, timingRecordKey } from "../src/playback/timing-history.ts";

function storage() {
  const values = new Map();
  return {
    get length() { return values.size; }, key: index => [...values.keys()][index] ?? null,
    getItem: key => values.get(key) ?? null, setItem: (key, value) => values.set(key, value),
    removeItem: key => values.delete(key),
  };
}

function scenario(t, store = storage()) {
  let download;
  let blob;
  let revoked = false;
  class Element {
    children = [];
    textContent = "";
    setAttribute() {}
    append(...children) { this.children.push(...children); }
    set innerHTML(_) {
      this.nodes = Object.fromEntries(["p", "dl", "[data-timing-history]", "[data-timing-export]", "[data-timing-clear]"]
        .map(key => [key, new Element()]));
    }
    querySelector(selector) { return this.nodes[selector]; }
    click() { download = { blob, filename: this.download }; }
    remove() {}
  }
  for (const [name, value] of Object.entries({
    document: { createElement: () => new Element(), body: new Element() },
    window: { localStorage: store, location: { pathname: "/visit-lab.html" }, setTimeout: callback => { callback(); return 1; } },
  })) {
    const original = Object.getOwnPropertyDescriptor(globalThis, name);
    Object.defineProperty(globalThis, name, { configurable: true, value });
    t.after(() => {
      if (original) Object.defineProperty(globalThis, name, original);
      else delete globalThis[name];
    });
  }
  t.mock.method(URL, "createObjectURL", value => { blob = value; return "blob:timings"; });
  t.mock.method(URL, "revokeObjectURL", () => { revoked = true; });
  let section;
  const render = setupTimingPanel({ before: node => { section = node; } });
  return { render, section, store, download: () => download, revoked: () => revoked };
}

const snapshot = changes => ({
  sessionId: "s1", turnId: "t1", artworkId: "A001", trigger: "user_speech", status: "completed",
  server: { stt_ms: 120, rag_first_text_ms: 250, tts_first_ms: 400 }, firstPlaybackMs: 850, ...changes,
});

test("timing panel formats stages and clears missing values when the next turn starts", t => {
  const { render, section } = scenario(t);
  render(snapshot());
  const values = () => Object.fromEntries(section.nodes.dl.children.map(row => row.children.map(cell => cell.textContent)));
  assert.equal(values().STT, "0.120초");
  assert.equal(values()["RAG → 첫 텍스트"], "0.250초");
  assert.equal(values()["클라이언트 기준 → 첫 재생 시작"], "0.850초");
  assert.match(section.nodes.p.textContent, /음성 질문 · 재생 완료/);

  render(snapshot({ turnId: "t2", trigger: "auto_commentary", status: "running", server: {}, firstPlaybackMs: undefined }));
  assert.ok(Object.values(values()).every(value => value === "—"));
  assert.match(section.nodes.p.textContent, /자동 해설 · 진행 중 · 서버 측정값 대기\/미지원 · 턴 t2/);
});

test("running turns are not saved; repeated final updates replace one record and export a downloadable CSV", async t => {
  const app = scenario(t);
  app.render(snapshot({ status: "running" }));
  assert.equal(app.store.length, 0);
  assert.equal(app.section.nodes["[data-timing-export]"].disabled, true);
  for (const status of ["completed", "cancelled", "error", "disconnected"]) {
    app.render(snapshot({ status }));
    assert.equal(app.store.length, 1);
    assert.equal(loadTimingHistory(app.store)[0].status, status);
  }
  app.render(snapshot({ sessionId: "s2", server: {}, artworkId: null }));
  assert.equal(app.store.length, 2);
  app.section.nodes["[data-timing-export]"].onclick();
  const { blob, filename } = app.download();
  assert.match(filename, /^turn-timings-.*\.csv$/);
  const bytes = new Uint8Array(await blob.arrayBuffer());
  assert.deepEqual([...bytes.slice(0, 3)], [0xef, 0xbb, 0xbf]);
  const csv = await blob.text();
  assert.equal(csv.trimEnd().split("\r\n").length, 3);
  assert.ok(csv.includes('"A001"'));
  assert.ok(csv.includes('"/visit-lab.html"'));
  assert.equal(app.revoked(), true);
});

test("saved records restore on page setup and clearing preserves unrelated local storage", t => {
  const store = storage();
  store.setItem("unrelated", "keep");
  const record = { ...snapshot(), savedAt: "2026-11-06T00:00:00.000Z", page: "/audio_lab" };
  store.setItem(timingRecordKey(record), JSON.stringify(record));
  const app = scenario(t, store);
  assert.match(app.section.nodes["[data-timing-history]"].textContent, /기록 1개/);
  assert.equal(app.section.nodes["[data-timing-export]"].disabled, false);
  app.section.nodes["[data-timing-clear]"].onclick();
  assert.equal(store.length, 1);
  assert.equal(store.getItem("unrelated"), "keep");
  assert.equal(app.section.nodes["[data-timing-export]"].disabled, true);
});

test("storage failure does not interrupt rendering or prevent exporting in-memory records", async t => {
  const app = scenario(t, {
    get length() { throw new Error("storage blocked"); },
    setItem() { throw new Error("quota exceeded"); },
  });
  assert.doesNotThrow(() => app.render(snapshot()));
  assert.match(app.section.nodes["[data-timing-history]"].textContent, /quota exceeded/);
  app.section.nodes["[data-timing-export]"].onclick();
  assert.ok((await app.download().blob.text()).includes('"t1"'));
  assert.match(app.section.nodes["[data-timing-history]"].textContent, /storage blocked/);
});

test("a later successful save retries earlier in-memory records", t => {
  const store = storage();
  const write = store.setItem;
  let blocked = true;
  store.setItem = (key, value) => {
    if (blocked) throw new Error("quota exceeded");
    write(key, value);
  };
  const app = scenario(t, store);
  app.render(snapshot());
  assert.equal(store.length, 0);
  blocked = false;
  app.render(snapshot({ turnId: "t2" }));
  assert.deepEqual(loadTimingHistory(store).map(record => record.turnId), ["t1", "t2"]);
  assert.match(app.section.nodes["[data-timing-history]"].textContent, /기록 2개 · 브라우저 자동 저장/);
});
