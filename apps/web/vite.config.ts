import { fileURLToPath } from "node:url";
import { defineConfig } from "vite";

const corePort = process.env.CORE_PORT ?? "8000";
const coreTarget = process.env.CORE_PROXY_TARGET ?? `http://127.0.0.1:${corePort}`;

export default defineConfig({
  build: {
    rolldownOptions: {
      input: {
        main: fileURLToPath(new URL("./index.html", import.meta.url)),
        audioLab: fileURLToPath(new URL("./audio-lab.html", import.meta.url)),
        captureLab: fileURLToPath(new URL("./capture-lab.html", import.meta.url)),
      },
    },
  },
  server: {
    host: "127.0.0.1",
    allowedHosts: ["web"],
    port: Number(process.env.WEB_PORT ?? "5173"),
    strictPort: true,
    proxy: {
      "/api": coreTarget,
      "/ws": { target: coreTarget, ws: true },
    },
  },
});
