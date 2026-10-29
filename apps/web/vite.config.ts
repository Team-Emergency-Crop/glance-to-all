import { fileURLToPath } from "node:url";
import { defineConfig } from "vite";

const corePort = process.env.CORE_PORT ?? "8000";

export default defineConfig({
  build: {
    rolldownOptions: {
      input: {
        main: fileURLToPath(new URL("./index.html", import.meta.url)),
        audioLab: fileURLToPath(new URL("./audio-lab.html", import.meta.url)),
        captureLab: fileURLToPath(new URL("./capture-lab.html", import.meta.url)),
        s1Lab: fileURLToPath(new URL("./s1-lab.html", import.meta.url)),
      },
    },
  },
  server: {
    host: "127.0.0.1",
    port: Number(process.env.WEB_PORT ?? "5173"),
    strictPort: true,
    proxy: {
      "/api": `http://127.0.0.1:${corePort}`,
      "/ws": { target: `ws://127.0.0.1:${corePort}`, ws: true },
    },
  },
});
