import "./docent.css";

type Artwork = { id: string; title: string; room: string; introduction: string; questions: string[] };
type Chat = {
  art: Artwork;
  ws: WebSocket;
  log: HTMLElement;
  state: "connecting" | "ready" | "closed" | "unavailable";
  answer: HTMLElement | null;
  receivedText: boolean;
  draft: string;
};

const el = <T extends HTMLElement>(id: string) => document.getElementById(id) as T;
const back = el<HTMLAnchorElement>("docent-back");
if (document.referrer) {
  const previous = new URL(document.referrer);
  if (previous.origin === location.origin && !/^\/docent(?:\.html|\/)?$/.test(previous.pathname)) {
    back.href = previous.href;
    back.onclick = event => {
      if (history.length > 1 && event.button === 0 && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey) {
        event.preventDefault();
        history.back();
      }
    };
  }
}
const choices = el("choices");
const transcripts = el("transcripts");
const question = el<HTMLTextAreaElement>("question");
const send = el<HTMLButtonElement>("send");
const reconnect = el<HTMLButtonElement>("reconnect");
const reload = el<HTMLButtonElement>("reload");
const connection = el("connection");
const announcement = el("announcement");
const chats = new Map<string, Chat>();
let active: Chat | null = null;
const motionAllowed = window.matchMedia("(prefers-reduced-motion: no-preference)");
let artworkFade: Animation | undefined;
motionAllowed.addEventListener("change", () => {
  if (!motionAllowed.matches) artworkFade?.cancel();
});

function node(tag: string, className: string, text = ""): HTMLElement {
  const element = document.createElement(tag);
  element.className = className;
  element.textContent = text;
  return element;
}

function updateControls(): void {
  const ready = active?.state === "ready";
  question.disabled = !ready;
  send.disabled = !ready || Boolean(active?.answer) || !question.value.trim();
  if (!active) return;
  active.log.querySelectorAll<HTMLButtonElement>(".suggestion").forEach(button => {
    button.disabled = !ready || Boolean(active?.answer);
  });
  reconnect.hidden = active.state !== "closed" && active.state !== "unavailable";
  if (active.state === "closed") connection.textContent = "연결이 종료됐습니다. 다시 연결하면 이 작품의 새 대화가 시작됩니다.";
  else if (active.state === "unavailable") connection.textContent = "도슨트를 준비 중입니다. 잠시 후 다시 연결해 주세요.";
  else if (!ready) connection.textContent = "연결 중…";
  else connection.textContent = active.answer ? "답변 중" : "질문을 기다리고 있어요";
}

function welcome(chat: Chat): void {
  const block = node("div", "welcome");
  block.append(node("h3", "", "무엇이 궁금하신가요?"));
  const examples = node("div", "suggestions");
  for (const text of chat.art.questions) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "suggestion";
    button.textContent = text;
    button.onclick = () => submit(text);
    examples.append(button);
  }
  block.append(examples);
  chat.log.replaceChildren(block);
}

function message(chat: Chat, who: "user" | "assistant", value: string): HTMLElement {
  const item = node("div", `message ${who}`);
  const bubble = node("p", "bubble", value);
  item.append(node("span", "speaker", who === "user" ? "나" : "도슨트"), bubble);
  chat.log.append(item);
  chat.log.scrollTop = chat.log.scrollHeight;
  return bubble;
}

function endAnswer(chat: Chat, error?: string): void {
  if (error) {
    if (!chat.receivedText) chat.answer?.parentElement?.remove();
    chat.log.append(node("p", "error", error));
    chat.log.scrollTop = chat.log.scrollHeight;
  }
  if (active === chat) announcement.textContent = error ?? chat.answer?.textContent ?? "";
  chat.answer = null;
  if (active === chat) updateControls();
}

function appendAnswerDelta(bubble: HTMLElement, text: string): void {
  const content = document.createTextNode(text);
  if (!bubble.isConnected || !motionAllowed.matches) {
    bubble.append(content);
    return;
  }
  const part = document.createElement("span");
  part.append(content);
  bubble.append(part);
  const fade = part.animate([{ opacity: 0.35 }, { opacity: 1 }], { duration: 120, easing: "ease-out" });
  fade.onfinish = () => part.replaceWith(content);
}

function submit(value: string): void {
  const chat = active;
  const text = value.trim();
  if (!chat || chat.state !== "ready" || chat.answer || chat.ws.readyState !== WebSocket.OPEN || !text || text.length > 2000) return;
  chat.ws.send(text);
  chat.log.querySelector(".welcome")?.remove();
  message(chat, "user", text);
  chat.answer = message(chat, "assistant", "답변을 준비하고 있어요");
  const dots = node("span", "waiting-dots");
  dots.setAttribute("aria-hidden", "true");
  for (let i = 0; i < 3; i++) dots.append(node("span", "", "."));
  chat.answer.append(dots);
  chat.receivedText = false;
  question.value = "";
  announcement.textContent = "답변을 준비하고 있어요.";
  updateControls();
}

function openChat(art: Artwork): Chat {
  const url = new URL(`/ws/docent/${art.id}`, location.href);
  url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
  const ws = new WebSocket(url);
  const log = node("div", "transcript");
  log.setAttribute("role", "log");
  log.setAttribute("aria-label", "대화 내용");
  log.setAttribute("aria-live", "off");
  const chat: Chat = { art, ws, log, state: "connecting", answer: null, receivedText: false, draft: "" };
  chats.set(art.id, chat);
  welcome(chat);
  ws.onmessage = event => {
    if (chats.get(art.id) !== chat) return;
    let data;
    try { data = JSON.parse(event.data); }
    catch { ws.close(); return; }
    if (data.type === "ready") {
      chat.state = "ready";
      if (active === chat) updateControls();
    } else if (data.type === "text" && typeof data.text === "string" && chat.answer) {
      const following = log.scrollHeight - log.scrollTop - log.clientHeight < 45;
      if (!chat.receivedText) chat.answer.replaceChildren();
      chat.receivedText = true;
      appendAnswerDelta(chat.answer, data.text);
      if (following) log.scrollTop = log.scrollHeight;
    } else if (data.type === "done" || data.type === "error") {
      endAnswer(chat, data.type === "error" ? data.text : undefined);
    }
  };
  ws.onclose = event => {
    if (chats.get(art.id) !== chat) return;
    chat.state = event.code === 1013 ? "unavailable" : "closed";
    if (chat.answer) endAnswer(chat, "연결이 끊겨 답변을 마치지 못했어요.");
    if (active === chat) updateControls();
  };
  return chat;
}

function selectArtwork(art: Artwork): void {
  if (active) active.draft = question.value;
  active = chats.get(art.id) ?? openChat(art);
  question.value = active.draft;
  announcement.textContent = "";
  for (const button of choices.querySelectorAll<HTMLButtonElement>("button")) {
    button.setAttribute("aria-pressed", String(button.value === art.id));
  }
  const photo = el<HTMLImageElement>("photo");
  photo.src = `/docent-artworks/${art.id}.webp`;
  photo.alt = art.title;
  el("art-title").textContent = art.title;
  el("room").textContent = art.room;
  el("introduction").textContent = art.introduction;
  transcripts.replaceChildren(active.log);
  active.log.scrollTop = active.log.scrollHeight;
  updateControls();
}

function closeChats(): void {
  active = null;
  for (const chat of chats.values()) chat.ws.close();
  chats.clear();
}

async function loadArtworks(): Promise<void> {
  const status = el("catalog-status");
  reload.hidden = true;
  status.hidden = false;
  status.textContent = "전시품을 불러오는 중입니다.";
  try {
    const response = await fetch("/api/docent/artworks");
    if (!response.ok) throw new Error();
    const artworks: Artwork[] = await response.json();
    if (!artworks.length) throw new Error();
    choices.replaceChildren();
    for (const art of artworks) {
      const button = document.createElement("button");
      button.className = "choice";
      button.type = "button";
      button.value = art.id;
      button.setAttribute("aria-label", art.title);
      const thumb = document.createElement("img");
      thumb.src = `/docent-artworks/${art.id}.webp`;
      thumb.alt = "";
      button.append(thumb, node("span", "", art.id === "759_29229" ? "선각왕사 혜근" : art.title));
      button.onclick = () => {
        if (active?.art.id === art.id) return;
        selectArtwork(art);
        artworkFade?.cancel();
        if (motionAllowed.matches) {
          artworkFade = el("gallery").animate([{ opacity: 0 }, { opacity: 1 }], { duration: 180, easing: "ease-out" });
        }
      };
      choices.append(button);
    }
    status.hidden = true;
    el("gallery").hidden = false;
    selectArtwork(artworks[0]);
  } catch {
    status.hidden = false;
    status.textContent = "전시품을 불러오지 못했습니다. 잠시 후 다시 시도해 주세요.";
    reload.hidden = false;
  }
}

el<HTMLFormElement>("composer").onsubmit = event => {
  event.preventDefault();
  submit(question.value);
};
question.oninput = updateControls;
question.onkeydown = event => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
    event.preventDefault();
    submit(question.value);
  }
};
reconnect.onclick = () => {
  if (!active) return;
  const art = active.art;
  chats.delete(art.id);
  selectArtwork(art);
};
el("reset").onclick = () => {
  if (!active) return;
  const art = active.art;
  closeChats();
  selectArtwork(art);
  announcement.textContent = "모든 작품의 대화를 초기화했습니다.";
};
reload.onclick = () => void loadArtworks();
window.addEventListener("pagehide", closeChats);
window.addEventListener("pageshow", event => { if (event.persisted) void loadArtworks(); });
void loadArtworks();
