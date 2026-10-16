import { defineConfig } from "vite";

const corePort = process.env.CORE_PORT ?? "8000";

export default defineConfig({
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
