import { createServer } from "node:http";
import { appendFile } from "node:fs/promises";
import { pathToFileURL } from "node:url";
import { validateTurn } from "./turn-metrics.mjs";

/** Local experiment sink. No audio or question text unless the client explicitly opts in. */
export function createMetricsCollector(file) {
  return createServer(async (req, res) => {
    res.setHeader("Access-Control-Allow-Origin", "*");
    res.setHeader("Access-Control-Allow-Headers", "Content-Type");
    res.setHeader("Access-Control-Allow-Methods", "POST, OPTIONS");
    if (req.method === "OPTIONS") { res.writeHead(204).end(); return; }
    if (req.method !== "POST" || req.url !== "/metrics") { res.writeHead(404).end(); return; }
    if (!req.headers["content-type"]?.startsWith("application/json")) { res.writeHead(415).end(); return; }
    try {
      const chunks = []; let size = 0;
      for await (const chunk of req) {
        size += chunk.length;
        if (size > 16384) { res.writeHead(413).end(); return; }
        chunks.push(chunk);
      }
      let row;
      try { row = validateTurn(JSON.parse(Buffer.concat(chunks).toString("utf8"))); }
      catch { res.writeHead(400).end(); return; }
      await appendFile(file, JSON.stringify(row) + "\n", "utf8");
      res.writeHead(204).end();
    } catch { if (!res.headersSent) res.writeHead(500).end(); }
  });
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const [, , file, host = "127.0.0.1", port = "8788"] = process.argv;
  if (!file || !Number.isInteger(Number(port)) || Number(port) < 1 || Number(port) > 65535) {
    console.error("Usage: node tools/aiui-probe/collect-turn-metrics.mjs output.jsonl [host] [port]");
    process.exitCode = 1;
  } else {
    const server = createMetricsCollector(file);
    server.on("error", error => { console.error(error.message); process.exitCode = 1; });
    server.listen(Number(port), host, () => console.log(`Metric collector: http://${host}:${port}/metrics → ${file}`));
  }
}
