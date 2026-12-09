import "./live.css";
import { LiveAudio } from "./live-audio.ts";
import {
  barPercent, boxPercent, frameLabel, statusLabel, timeAxis, timingGroups, timingLabel, timingValue, triggerLabel,
  type Bar, type LiveFrame, type LiveSnapshot, type LiveTurn,
} from "./live-view.ts";
import { PlaybackQueue } from "./playback/queue.ts";

const POLL_MS = 300;

const el = <T extends HTMLElement>(id: string) => document.getElementById(id) as T;
const node = (tag: string, className: string, text = "") => {
  const element = document.createElement(tag);
  element.className = className;
  element.textContent = text;
  return element;
};

const sound = el<HTMLButtonElement>("sound");
const soundStatus = el("sound-status");
const photo = el<HTMLImageElement>("photo");
const transcript = el("transcript");

let soundOn = false;
const queue = new PlaybackQueue({
  onChange: snapshot => {
    soundStatus.textContent = snapshot.state === "blocked"
      ? "브라우저가 재생을 막았습니다. 소리를 껐다가 다시 켜 주세요."
      : snapshot.error ?? "";
  },
});
const audio = new LiveAudio(queue, async (turnId, seq, signal) => {
  const response = await fetch(`/api/live/audio/${encodeURIComponent(turnId)}/${seq}`, {
    cache: "no-store", signal: AbortSignal.any([signal, AbortSignal.timeout(5000)]),
  });
  if (response.status === 404) return null;
  if (!response.ok) throw new Error();
  return response.blob();
});

function setSound(on: boolean): void {
  soundOn = on;
  sound.textContent = on ? "소리 끄기" : "소리 켜기";
  sound.setAttribute("aria-pressed", String(on));
  if (on) audio.enable();
  else audio.disable();
}

// 같은 값을 다시 쓰지 않아 상태 알림과 선택 영역이 300ms마다 흔들리지 않게 한다.
function setText(element: HTMLElement, text: string): void {
  if (element.textContent !== text) element.textContent = text;
}

function renderArtwork(artwork: LiveTurn["artwork"]): void {
  const title = artwork?.title ?? "작품 인식 대기 중";
  setText(el("art-title"), title);
  setText(el("transcript-title"), title);
  photo.hidden = !artwork;
  el("photo-empty").hidden = !!artwork;
  if (artwork && photo.getAttribute("src") !== artwork.image) {
    photo.src = artwork.image;
    photo.alt = artwork.title;
  }
}

// 작품이 인식될 때만 버전이 바뀌므로, 사진은 버전이 바뀐 때에만 다시 받는다.
let frameVersion = 0;
function renderFrame(frame: LiveFrame | null | undefined): void {
  const panel = el("detection-frame");
  if (!frame) {
    if (frameVersion !== 0 || !panel.textContent) { frameVersion = 0; panel.replaceChildren("작품 인식 대기 중"); }
    return;
  }
  if (frame.version === frameVersion) return;
  frameVersion = frame.version;
  const shot = node("div", "shot");
  const image = document.createElement("img");
  image.src = frame.image;
  image.alt = `${frame.title || frame.artwork_id} 인식 프레임`;
  shot.append(image);
  if (frame.box) {
    const box = node("div", "box");
    const at = boxPercent(frame.box);
    Object.assign(box.style, { left: `${at.left}%`, top: `${at.top}%`, width: `${at.width}%`, height: `${at.height}%` });
    box.append(node("span", "box-label", frameLabel(frame)));
    shot.append(box);
  }
  panel.replaceChildren(shot);
}

function renderTranscript(text: string): void {
  const shown = transcript.textContent ?? "";
  if (text === shown) return;
  const following = transcript.scrollHeight - transcript.scrollTop - transcript.clientHeight < 45;
  // 구절이 늘면 뒤에만 덧붙이고, 다른 턴의 글이면 새로 쓴다.
  if (shown && text.startsWith(shown)) transcript.append(node("span", "added", text.slice(shown.length)));
  else transcript.textContent = text;
  if (following) transcript.scrollTop = transcript.scrollHeight;
}

let drawn = "";
function renderTimings(timings: Record<string, number>, trigger: string): void {
  const signature = JSON.stringify([timings, trigger]);
  if (signature === drawn) return;
  drawn = signature;

  const groups = timingGroups(timings, trigger);
  const axis = timeAxis(groups.flatMap(group => group.bars.flatMap(bar => bar.ms ?? [])));
  const barRow = (bar: Bar) => {
    const row = node("li", "bar-row");
    const track = node("div", "track");
    track.style.setProperty("--step", `${100 / (axis.ticks.length - 1)}%`);
    if (bar.ms !== null) {
      const fill = node("span", "fill");
      fill.style.width = `${barPercent(bar.ms, axis.max)}%`;
      track.title = `${bar.label}: ${bar.ms} ms`;
      track.append(fill);
    }
    row.append(node("span", "bar-label", bar.label), track, node("span", bar.ms === null ? "bar-value pending" : "bar-value", bar.text));
    return row;
  };
  // 파트(체감·Vision·RAG·Voice)마다 연한 배경의 묶음으로 나눈다. 가로축은 모든 묶음이 함께 쓴다.
  el("bars").replaceChildren(...groups.map(group => {
    const section = node("li", "bar-group");
    section.dataset.part = group.key;
    const head = node("div", "group-head");
    head.append(node("h3", "", group.title));
    if (group.note) head.append(node("span", "group-note", group.note));
    const rows = node("ul", "group-rows");
    rows.append(...group.bars.map(barRow));
    section.append(head, rows);
    return section;
  }));
  el("ticks").replaceChildren(...axis.ticks.map(tick => {
    const label = node("span", "", tick.label);
    label.style.left = `${barPercent(tick.ms, axis.max)}%`;
    return label;
  }));
  el("detail-rows").replaceChildren(...Object.entries(timings).map(([key, value]) => {
    const row = document.createElement("tr");
    const name = node("th", "", timingLabel(key));
    name.setAttribute("scope", "row");
    row.append(name, node("td", "", timingValue(key, value)));
    return row;
  }));
}

function render({ turn, frame }: LiveSnapshot): void {
  renderFrame(frame);
  el("empty").hidden = !!turn;
  el("board").hidden = !turn;
  setText(el("turn-status"), turn ? statusLabel(turn.status) : "-");
  el("turn-status").dataset.status = turn ? turn.status ?? "running" : "";
  setText(el("trigger"), turn ? triggerLabel(turn.trigger) : "-");
  if (!turn) {
    transcript.textContent = "";
    return;
  }
  renderArtwork(turn.artwork);
  renderTranscript(turn.text);
  renderTimings(turn.timings, turn.trigger);
}

function setConnection(connected: boolean): void {
  setText(el("connection"), connected ? "연결됨" : "연결 끊김");
  el("connection").dataset.status = connected ? "completed" : "error";
  if (!connected) setText(el("empty"), "서버에 연결할 수 없습니다. 계속 다시 시도합니다.");
  else setText(el("empty"), "아직 해설이 없습니다. 안경이나 웹에서 관람을 시작하면 여기에 표시됩니다.");
}

// 응답이 끝난 뒤에 다음 조회를 예약해 요청이 겹치지 않게 한다.
async function poll(): Promise<void> {
  try {
    const response = await fetch("/api/live/latest", { cache: "no-store", signal: AbortSignal.timeout(3000) });
    if (!response.ok) throw new Error();
    const snapshot: LiveSnapshot = await response.json();
    render(snapshot);
    audio.update(snapshot);
    setConnection(true);
  } catch {
    setConnection(false);
  } finally {
    setTimeout(poll, POLL_MS);
  }
}

sound.onclick = () => setSound(!soundOn);
window.addEventListener("pagehide", () => setSound(false));
void poll();
