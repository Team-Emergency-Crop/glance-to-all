import { fileURLToPath } from "node:url";
import { defineConfig } from "vite";

const corePort = process.env.CORE_PORT ?? "8000";
const coreTarget = process.env.CORE_PROXY_TARGET ?? `http://127.0.0.1:${corePort}`;

export default defineConfig({
  plugins: [{
    name: "lab-routes",
    configureServer(server) {
      const pages: Record<string, string> = {
        "/docent": "/docent.html",
        "/docent/": "/docent.html",
        "/live": "/live.html",
        "/live/": "/live.html",
        "/audio_lab": "/audio-lab.html",
        "/audio_lab/": "/audio-lab.html",
        "/vision_lab": "/capture-lab.html",
        "/vision_lab/": "/capture-lab.html",
        // RAG 실험실: 개발 서버의 페이지 별칭입니다.
        "/rag_lab": "/rag-lab.html",
        "/rag_lab/": "/rag-lab.html",
        // RAG 실험실 별칭 끝.
        "/visit_lab": "/visit-lab.html",
        "/visit_lab/": "/visit-lab.html",
      };
      server.middlewares.use((request, _response, next) => {
        const url = new URL(request.url ?? "/", "http://localhost");
        const page = pages[url.pathname];
        if (page) request.url = page + url.search;
        next();
      });
    },
  }],
  build: {
    rolldownOptions: {
      input: {
        main: fileURLToPath(new URL("./index.html", import.meta.url)),
        docent: fileURLToPath(new URL("./docent.html", import.meta.url)),
        live: fileURLToPath(new URL("./live.html", import.meta.url)),
        audioLab: fileURLToPath(new URL("./audio-lab.html", import.meta.url)),
        captureLab: fileURLToPath(new URL("./capture-lab.html", import.meta.url)),
        s1Lab: fileURLToPath(new URL("./s1-lab.html", import.meta.url)),
        visitLab: fileURLToPath(new URL("./visit-lab.html", import.meta.url)),
        // RAG 실험실: 배포용 정적 빌드에 포함합니다.
        ragLab: fileURLToPath(new URL("./rag-lab.html", import.meta.url)),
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
      "/team/turn-records": coreTarget,
      "/ws": { target: coreTarget, ws: true },
    },
  },
});
