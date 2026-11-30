import assert from "node:assert/strict";
import { test } from "node:test";
import { mkdtemp, readFile, unlink, rmdir } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { createMetricsCollector } from "../collect-turn-metrics.mjs";

test("collector persists valid final metrics, rejects malformed and oversized requests", async () => {
  const dir = await mkdtemp(join(tmpdir(), "glance-metrics-")), file = join(dir, "turns.jsonl");
  const server = createMetricsCollector(file);
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  try {
    const url = `http://127.0.0.1:${server.address().port}/metrics`;
    const send = body => fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    const row = { schema: "glance.audio-turn.v1", session_id: "s", client_utterance_id: "u", turn_id: null,
      input_mode: "aiui_stt", trigger: "user_speech", status: "discarded", client: {}, server: {}, received_count: 0, underrun_count: 0 };
    assert.equal((await send(row)).status, 204);
    assert.equal((await send({})).status, 400);
    assert.equal((await send("x".repeat(17000))).status, 413);
    assert.deepEqual(JSON.parse((await readFile(file, "utf8")).trim()), row);
  } finally {
    await new Promise(resolve => server.close(resolve));
    await unlink(file); await rmdir(dir);
  }
});
