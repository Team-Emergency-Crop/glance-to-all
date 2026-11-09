import "./style.css";

document.querySelector<HTMLDivElement>("#app")!.innerHTML = `
  <p class="eyebrow">GLANCE-TO-ALL · DEVELOPMENT</p>
  <h1>개발 연결 확인</h1>
  <p>Web · Core · Vision의 최소 실행 환경입니다.<br>작품 인식과 음성 대화는 각 파트에서 연결할 예정입니다.</p>
  <nav class="actions lab-links" aria-label="실험실 이동">
    <a class="button-link" href="/audio_lab">오디오 실험실</a>
    <a class="button-link" href="/vision_lab">Vision · 카메라 실험실</a>
    <a class="button-link" href="/visit_lab">카메라 · Core 통합</a>
    <!-- RAG 실험실 이동 링크 -->
    <a class="button-link" href="/rag_lab">RAG 실험실</a>
    <a class="button-link" id="turn-records-link" href="/team/turn-records" hidden>턴 기록</a>
  </nav>
  <section aria-label="서비스 상태">
    <div class="status"><span>Core API</span><strong id="core">확인 전</strong></div>
    <div class="status"><span>Vision gRPC</span><strong id="vision">확인 전</strong></div>
    <button id="check">연결 상태 확인</button>
  </section>
  <section aria-label="세션 연결">
    <h2>WebSocket 세션</h2>
    <div class="actions">
      <button id="connect">세션 연결</button>
      <button id="ping" disabled>응답 확인</button>
      <button id="disconnect" disabled>연결 종료</button>
    </div>
    <pre id="events" aria-live="polite">연결 전</pre>
  </section>
  <p class="note">이 화면에서는 카메라·마이크 권한을 요청하지 않습니다. 각 실험실에서 시작 버튼을 눌러 기능을 확인할 수 있습니다.</p>
`;

const element = <T extends HTMLElement>(id: string) => document.getElementById(id) as T;
void fetch("/team/turn-records", { method: "HEAD" })
  .then((response) => {
    if (response.ok) element<HTMLAnchorElement>("turn-records-link").hidden = false;
  })
  .catch(() => {});

let socket: WebSocket | null = null;
const logLines: string[] = [];
function log(message: unknown) {
  logLines.unshift(typeof message === "string" ? message : JSON.stringify(message, null, 2));
  element("events").textContent = logLines.slice(0, 6).join("\n\n");
}

element<HTMLButtonElement>("check").onclick = async () => {
  for (const [id, path] of [["core", "/api/health"], ["vision", "/api/vision/status"]]) {
    try {
      const response = await fetch(path);
      const body = await response.json();
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      element(id).textContent = id === "core" ? "연결됨" : `${body.transport} · 모델 미연결`;
    } catch (error) {
      element(id).textContent = "연결 실패";
      log(String(error));
    }
  }
};

element<HTMLButtonElement>("connect").onclick = () => {
  if (socket && socket.readyState !== WebSocket.CLOSED) return;
  const protocol = location.protocol === "https:" ? "wss:" : "ws:";
  socket = new WebSocket(`${protocol}//${location.host}/ws/session`);
  socket.binaryType = "arraybuffer";
  element<HTMLButtonElement>("connect").disabled = true;
  socket.onopen = () => {
    element<HTMLButtonElement>("ping").disabled = false;
    element<HTMLButtonElement>("disconnect").disabled = false;
  };
  socket.onmessage = (event) => {
    if (event.data instanceof ArrayBuffer) {
      log(`음성 프레임 ${event.data.byteLength} bytes · 재생은 오디오 실험실에서 확인하세요.`);
      return;
    }
    try { log(JSON.parse(event.data)); }
    catch { log("서버 메시지의 JSON 형식을 확인하세요."); }
  };
  socket.onerror = () => log("WebSocket 연결 오류");
  socket.onclose = () => {
    element<HTMLButtonElement>("connect").disabled = false;
    element<HTMLButtonElement>("ping").disabled = true;
    element<HTMLButtonElement>("disconnect").disabled = true;
    log("세션 연결 종료");
    socket = null;
  };
};
element<HTMLButtonElement>("ping").onclick = () => {
  if (socket?.readyState === WebSocket.OPEN) {
    socket.send(JSON.stringify({ type: "ping", request_id: crypto.randomUUID() }));
  }
};
element<HTMLButtonElement>("disconnect").onclick = () => socket?.close();
window.addEventListener("pagehide", () => socket?.close());
