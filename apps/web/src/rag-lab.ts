import "./style.css";
import "./rag-lab.css";
import {
  LAB_API, RETRIEVAL_LABELS, SEARCH_SCOPE_LABELS, RunLog, compareCandidates, createRun, exportRuns, isPrecomputedIntro, modeReadiness,
  identificationNotice, requestJson, runRetrievalMode, runSearchScope, streamRun,
  type CandidateRank, type Exhibit, type LabEvent, type LabRun, type LabStatus, type PromptMode, type RetrievalMode, type SearchScope, type ServiceTier,
} from "./rag-lab/client";
import { RunClock, formatStageTiming } from "./rag-lab/timing";

type Session = { session_id: string; artwork: { id: string; title: string }; history_limit: number };
type DocumentGroup = { parent_doc_id: string; title: string; doc_type: string; source: string; source_url: string | null; chunks: Record<string, unknown>[] };
type Documents = { artwork_id: string; documents: DocumentGroup[]; total_chunks: number };
type ActiveRun = { id: string; sessionId: string; controller: AbortController; settled: Promise<void>; finish: () => void };

const element = <T extends HTMLElement>(id: string) => document.getElementById(id) as T;
const artworkInput = element<HTMLSelectElement>("artwork");
const presetInput = element<HTMLSelectElement>("preset");
const modeInput = element<HTMLSelectElement>("retrieval-mode");
const rerankInput = element<HTMLSelectElement>("reranking");
const pinInput = element<HTMLSelectElement>("pin-description");
const displaySummaryInput = element<HTMLSelectElement>("display-summary");
const finalKInput = element<HTMLInputElement>("final-k");
const promptInput = element<HTMLSelectElement>("prompt-mode");
const rewriteTierInput = element<HTMLSelectElement>("rewrite-tier");
const generationTierInput = element<HTMLSelectElement>("generation-tier");
const scopeInput = element<HTMLSelectElement>("search-scope");
const questionInput = element<HTMLTextAreaElement>("question");
const questionArtwork = element<HTMLSelectElement>("question-artwork");
const introButton = element<HTMLButtonElement>("generate-intro");
const sendButton = element<HTMLButtonElement>("send-question");
const cancelButton = element<HTMLButtonElement>("cancel-run");
const newSessionButton = element<HTMLButtonElement>("new-session");
const prewarmButton = element<HTMLButtonElement>("prewarm");
let prewarming = false;
const log = new RunLog();
const runClock = new RunClock();
let timingTimer: ReturnType<typeof setInterval> | null = null;
let exhibits: Exhibit[] = [];
let status: LabStatus | null = null;
let session: Session | null = null;
let active: ActiveRun | null = null;
let closingRuns = 0;
let preparing = false;
let selectionEpoch = 0;
let selectionController: AbortController | null = null;
let selectedRunId: string | null = null;
let selectedTab = "process";
let renderScheduled = false;
let disposed = false;
let lastEvicted = 0;
let scopeInitialized = false;
let scopeTouched = false;

function text(value: unknown, fallback = "—"): string { return typeof value === "string" ? value : fallback; }
function object(value: unknown): Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : {};
}
function list(value: unknown): Record<string, unknown>[] { return Array.isArray(value) ? value.map(object) : []; }
function node<K extends keyof HTMLElementTagNameMap>(tag: K, content = "", className = ""): HTMLElementTagNameMap[K] {
  const result = document.createElement(tag);
  if (content) result.textContent = content;
  if (className) result.className = className;
  return result;
}
function notice(message: string, error = false): void {
  const target = element("notice");
  target.textContent = message;
  target.dataset.error = String(error);
}
function currentExhibit(): Exhibit | undefined { return exhibits.find(item => item.id === artworkInput.value); }
function selectedMode(): RetrievalMode { return modeInput.value as RetrievalMode; }
function selectedScope(): SearchScope { return scopeInput.value as SearchScope; }
function selectedTier(input: HTMLSelectElement): ServiceTier | undefined {
  const value = input.value;
  return value === "fast" || value === "default" ? value : undefined;
}
function runConfigurationLabel(run: LabRun): string {
  if (isPrecomputedIntro(run)) return "사전 해설 · 검색 미실행";
  const scope = runSearchScope(run);
  const label = scope ? `설정 범위: ${SEARCH_SCOPE_LABELS[scope]}` : "검색 범위 미기록";
  const skipped = latest(run, "retrieval")?.data.status === "not_requested" ? " · 검색 생략" : "";
  const rerank = run.rerank_enabled ? " · Cohere 재정렬 켬" : "";
  const prompt = run.prompt_mode === "few_shot" ? "Few-shot" : "Zero-shot";
  const settings = object(latest(run, "run_started")?.data.settings);
  const finalK = settings.final_k ?? run.final_k;
  const tiers = (["rewrite_service_tier", "generation_service_tier"] as const).map((key) => {
    const tier = key in settings ? settings[key] : run[key];
    if (tier === undefined) return "";
    return ` · ${key === "rewrite_service_tier" ? "재작성" : "생성"} 요청 ${text(tier, "API 설정")}`;
  }).join("");
  const pinned = settings.pin_artwork_description ?? run.pin_artwork_description;
  const limit = typeof finalK === "number" ? ` · ${pinned ? "추가 " : ""}근거 최대 ${finalK}개` : "";
  return `${RETRIEVAL_LABELS[runRetrievalMode(run)]} · ${label}${rerank}${skipped} · ${prompt}${pinned ? " · 작품 설명 고정" : ""}${limit}${tiers}`;
}
function renderModeStatus(): void {
  const ready = modeReadiness(status, selectedMode()), label = RETRIEVAL_LABELS[selectedMode()];
  const pill = element("connection-badge");
  pill.textContent = `${label} · ${ready.ready ? "설정·DB 준비됨" : "준비 필요"}`;
  pill.dataset.state = ready.ready ? "ready" : "error";
  if (status) {
    const s = status.settings;
    const embedding = selectedMode() === "bm25" ? "임베딩 API 사용 안 함" : `임베딩 ${text(s.embedding_model)}`;
    element("model-summary").textContent = `생성 ${text(s.llm_model)} · ${embedding} · ${text(s.collection)} · 검색 범위: ${SEARCH_SCOPE_LABELS[selectedScope()]}${!status.configured.decision ? " · Jev 키 미설정: 기준 방식 사용 가능" : ""}`;
    for (const option of modeInput.options) {
      const state = modeReadiness(status, option.value as RetrievalMode);
      option.title = state.error ?? "설정과 검색 색인이 준비됐습니다.";
    }
  }
}
function updateControls(): void {
  const ready = Boolean(session && !preparing && modeReadiness(status, selectedMode()).ready);
  introButton.disabled = !ready || prewarming || active !== null || closingRuns > 0;
  sendButton.disabled = !ready || prewarming || active !== null || closingRuns > 0 || !questionInput.value.trim()
    || (presetInput.value === "conditional" && !status?.configured.decision);
  questionInput.disabled = !session || preparing;
  questionArtwork.disabled = questionInput.disabled || active !== null || closingRuns > 0;
  cancelButton.disabled = active === null;
  presetInput.disabled = active !== null;
  modeInput.disabled = active !== null || closingRuns > 0;
  scopeInput.disabled = !status || preparing || active !== null || closingRuns > 0;
  rerankInput.disabled = scopeInput.disabled;
  pinInput.disabled = scopeInput.disabled;
  displaySummaryInput.disabled = scopeInput.disabled;
  element("final-k-label").textContent = pinInput.value === "on" ? "추가 검색 근거 수" : "최종 근거 수";
  promptInput.disabled = prewarming || scopeInput.disabled;
  rewriteTierInput.disabled = scopeInput.disabled || presetInput.value === "baseline";
  generationTierInput.disabled = prewarming || scopeInput.disabled;
  prewarmButton.disabled = prewarming || active !== null || !status?.configured.llm || !status.settings.generation_prompt_cache;
  const cohereOption = rerankInput.options[1];
  cohereOption.disabled = !status?.configured.reranker;
  cohereOption.textContent = status && cohereOption.disabled ? "Cohere · 키 미설정" : "Cohere 사용";
  if (cohereOption.disabled) rerankInput.value = "off";
  const modeLimit = status?.modes?.[selectedMode()]?.final_k_limit;
  const rerankLimit = status?.settings.rerank_candidates;
  const defaultK = status?.settings.final_k;
  finalKInput.disabled = scopeInput.disabled || modeLimit === undefined;
  if (modeLimit !== undefined && typeof defaultK === "number") {
    const limit = rerankInput.value === "on" && typeof rerankLimit === "number" ? Math.min(modeLimit, rerankLimit) : modeLimit;
    finalKInput.max = String(limit);
    finalKInput.placeholder = `기본 ${Math.min(defaultK, limit)} (1~${limit})`;
  }
  newSessionButton.disabled = !currentExhibit() || preparing;
  element("question-length").textContent = `${questionInput.value.length.toLocaleString()} / 2,000`;
  element<HTMLButtonElement>("download-selected").disabled = !log.find(selectedRunId);
  element<HTMLButtonElement>("download-all").disabled = log.runs.length === 0;
}
function scheduleRender(): void {
  if (renderScheduled || disposed) return;
  renderScheduled = true;
  requestAnimationFrame(() => {
    renderScheduled = false;
    if (disposed) return;
    runClock.retain(log.runs);
    if (!log.find(selectedRunId)) selectedRunId = log.runs.at(-1)?.run_id ?? null;
    renderConversation();
    renderInspector();
    element("record-summary").textContent = `${log.runs.length}개 실행 · ${(log.bytes / 1024).toFixed(1)} KiB / 5 MiB. 최근 20개 실행까지 보관합니다.${log.evicted ? ` 이전 기록 ${log.evicted}개가 상한에 따라 제거됐습니다.` : ""}`;
    if (log.evicted > lastEvicted) {
      notice("기록 상한에 따라 오래된 실행이 제거됐습니다. 필요한 기록은 다운로드해 보관하세요.");
      lastEvicted = log.evicted;
    }
    updateControls();
  });
}

const statusLabels: Record<LabRun["status"], string> = { running: "실행 중", completed: "완료", error: "오류", cancelled: "중단" };
function statusLabel(run: LabRun): string {
  return run.status === "running" && latest(run, "run_finished") ? "종료 확인 중" : statusLabels[run.status];
}
function badge(label: string, state?: string): HTMLSpanElement {
  const pill = node("span", label, "pill");
  if (state) pill.dataset.state = state;
  return pill;
}
function renderConversation(): void {
  const target = element("conversation");
  const wasAtBottom = target.scrollTop + target.clientHeight >= target.scrollHeight - 60;
  target.replaceChildren();
  element("conversation-empty").hidden = log.runs.length > 0;
  for (const run of log.runs) {
    const item = node("li", "", `turn${run.run_id === selectedRunId ? " selected" : ""}`);
    const heading = node("div", "", "turn-heading");
    const select = node("button", "", "turn-select");
    select.type = "button";
    select.setAttribute("aria-pressed", String(run.run_id === selectedRunId));
    select.append(node("span", `${run.unconfirmed_artwork ? "작품 미확정" : run.artwork.title} · ${run.kind === "intro" ? "자동 해설" : "질문"} · ${runConfigurationLabel(run)}${run.session_id !== session?.session_id ? " · 이전 대화" : ""}`, "turn-kind"), document.createTextNode(run.question));
    select.onclick = () => { selectedRunId = run.run_id; scheduleRender(); };
    heading.append(select, badge(statusLabel(run), run.status));
    const noticeText = identificationNotice(run);
    const reply = noticeText ? `작품 식별 안내 · ${noticeText}` : run.answer;
    item.append(heading, node("p", reply || (run.status === "running" ? "답변을 준비하고 있습니다…" : "생성된 답변이 없습니다."), "turn-answer"));
    if (run.kind === "question" && run.status === "completed") {
      const rewrite = formatStageTiming(runClock.stage(run, "rewriting"), "milliseconds");
      const generation = formatStageTiming(runClock.stage(run, "generation"), "milliseconds");
      item.append(node("p", `재작성 ${rewrite} / 생성 ${generation}`, "note"));
    }
    if (run.include_display_summary && !noticeText) {
      const display = latest(run, "display_summary")?.data;
      if (typeof display?.summary === "string" && display.summary) {
        const preview = node("div", "", "turn-display");
        preview.append(node("span", "글라스 화면 요약", "muted"));
        if (typeof display.title === "string" && display.title) preview.append(node("strong", display.title));
        preview.append(node("p", display.summary));
        item.append(preview);
      } else if (run.status === "completed") {
        item.append(node("p", "이 턴에는 화면 요약이 없습니다.", "note"));
      }
    }
    const terminalError = run.events.find(event => event.type === "run_error");
    if (terminalError || run.client_message) item.append(node("p", run.client_message || text(terminalError?.data.message, "실행 중 오류가 발생했습니다."), "turn-message"));
    if (!run.stream_complete && latest(run, "run_finished") && run.status !== "running") {
      item.append(node("p", "서버 완료 이벤트 뒤에 연결이 중단돼 응답 종료를 확인하지 못했습니다. 서버의 history 반영 여부는 확정할 수 없습니다.", "note"));
    } else if (run.status === "cancelled" && run.answer) {
      item.append(node("p", "중단 전의 부분 답변입니다. 완료된 assistant history로 사용하지 않습니다.", "note"));
    }
    if (run.truncated) item.append(node("p", "기록 크기 상한으로 일부 정보가 보존되지 않았습니다.", "turn-message"));
    target.append(item);
  }
  if (wasAtBottom && active?.id === selectedRunId) target.scrollTop = target.scrollHeight;
}

function latest(run: LabRun, type: string): LabEvent | undefined { return [...run.events].reverse().find(event => event.type === type); }
function addEmpty(target: HTMLElement, message: string): void { target.append(node("p", message, "empty-copy")); }
function jsonBlock(value: unknown): HTMLPreElement { return node("pre", JSON.stringify(value, null, 2)); }
function card(title: string): HTMLElement {
  const section = node("article", "", "detail-card");
  section.append(node("h3", title));
  return section;
}
function safeLink(value: unknown): HTMLAnchorElement | null {
  if (typeof value !== "string" || !value) return null;
  try {
    const url = new URL(value);
    if (!["https:", "http:"].includes(url.protocol)) return null;
    const a = node("a", "원문 열기 ↗");
    a.href = url.href;
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    return a;
  } catch { return null; }
}
function details(label: string, value: unknown): HTMLDetailsElement {
  const d = node("details");
  d.append(node("summary", label), jsonBlock(value));
  return d;
}
function renderProcess(target: HTMLElement, run: LabRun): void {
  const cached = latest(run, "auto_commentary");
  if (cached) {
    const section = card(isPrecomputedIntro(run) ? "사전 자동 해설 · 저장 문안 사용" : "사전 자동 해설 · 실시간 RAG로 전환");
    section.append(jsonBlock(cached.data));
    target.append(section);
  }
  const labels: [string, string][] = [["decision", "Routing · 검색과 재작성 판단"], ["rewrite", "Rewriting · 실제 검색 질의"], ["retrieval", "Retrieval · 검색 상태와 선택 근거"]];
  for (const [type, title] of labels) {
    const section = card(title);
    const event = latest(run, type);
    if (event) section.append(jsonBlock(event.data));
    else section.append(node("p", isPrecomputedIntro(run) ? "사전 해설을 사용하여 이 단계는 실행하지 않았습니다."
      : run.status === "running" ? "해당 단계의 결과를 기다리고 있습니다." : "이 실행에서는 해당 단계의 결과가 전달되지 않았습니다.", "note"));
    target.append(section);
  }
  for (const [type, title] of [["bm25_query", "BM25 · 토큰화한 검색 질의"], ["retrieval_fusion", "Hybrid · 순위 결합"]]) {
    const event = latest(run, type);
    if (event) { const section = card(title); section.append(jsonBlock(event.data)); target.append(section); }
  }
  const finished = latest(run, "run_finished") || latest(run, "run_error") || latest(run, "run_cancelled");
  if (finished) {
    const section = card("전체 실행 · 종료 상태와 시간");
    const data = { ...finished.data };
    delete data.answer;
    delete data.history;
    section.append(jsonBlock(data));
    target.append(section);
  }
  target.append(node("p", "Jev confidence와 검색 점수는 답변의 정답 확률이 아닙니다. found 상태여도 질문에 충분한 근거인지 별도로 확인하세요.", "note"));
}
function renderEvidence(target: HTMLElement, run: LabRun): void {
  if (isPrecomputedIntro(run)) {
    target.append(node("p", "사전 문안을 작성할 때 사용한 출처입니다. 이번 실행에서는 검색하지 않았으므로 순위·점수는 없습니다.", "note"));
    const sources = latest(run, "sources")?.data.sources;
    if (Array.isArray(sources)) {
      const entries = node("ul");
      for (const source of sources) if (typeof source === "string") entries.append(node("li", source));
      target.append(entries);
    } else addEmpty(target, run.status === "running"
      ? "사전 해설의 출처를 기다리고 있습니다."
      : "이 실행 기록에는 사전 해설의 출처가 수신되지 않았습니다.");
    return;
  }
  const retrieval = latest(run, "retrieval");
  const candidates = compareCandidates(run), mode = runRetrievalMode(run);
  if (retrieval) target.append(node("p", `검색 상태: ${text(retrieval.data.status)}${retrieval.data.reason ? ` · ${text(retrieval.data.reason)}` : ""}`, "note"));
  const sent = run.events.some(event => event.type === "prompt" && event.data.purpose === "answer");
  const pinned = list(retrieval?.data.pinned_evidence);
  if (sent && Array.isArray(retrieval?.data.evidence)) {
    const count = retrieval.data.evidence.length;
    const summary = Array.isArray(retrieval.data.pinned_evidence)
      ? `답변 생성 근거 · 고정 작품 설명 ${pinned.length}개 + 추가 검색 ${count}개`
      : `답변 생성에 실제 전달한 근거 ${count}개`;
    target.append(node("p", summary, "note"));
  }
  for (const row of pinned) {
    const section = card(`고정 작품 설명 · ${text(row.title)}`);
    section.append(node("p", text(row.text)), node("p", text(row.source), "note"),
      node("p", text(row.chunk_id), "evidence-id"));
    const link = safeLink(row.source_url);
    if (link) section.append(link);
    target.append(section);
  }
  if (!candidates.length) {
    if (pinned.length) return;
    addEmpty(target, retrieval ? "이 실행에는 검색 근거가 없습니다. 검색 생략·검색 불가·빈 결과는 실행 과정 탭에서 구분할 수 있습니다." : "검색 결과가 아직 없습니다.");
    return;
  }
  target.append(node("p", `검색 후보 ${candidates.length}개`, "note"));
  const columns = mode === "hybrid" ? ["dense", "bm25", "rrf"] as const : [mode];
  const labels = { dense: "Dense 순위 / 코사인 점수", bm25: "BM25 순위 / 원점수", rrf: "결합 순위 / RRF 점수" };
  const rankText = (value: CandidateRank | undefined) => value ? `#${value.rank} / ${value.score === undefined ? "미측정" : value.score.toFixed(4)}` : "—";
  const table = node("table", "", "candidate-table"), head = node("tr");
  for (const label of ["검색 후보", ...columns.map(column => labels[column]), "생성 근거"]) head.append(node("th", label));
  const thead = node("thead"); thead.append(head); table.append(thead);
  const body = node("tbody");
  for (const candidate of candidates) {
    const tr = node("tr"); tr.dataset.selected = String(candidate.selected);
    tr.append(node("td", text(candidate.evidence.title, candidate.chunkId)));
    for (const column of columns) tr.append(node("td", rankText(candidate[column])));
    tr.append(node("td", candidate.selected ? "선택됨" : "")); body.append(tr);
  }
  table.append(body);
  const scroll = node("div", "", "candidate-scroll"); scroll.append(table); target.append(scroll);
  if (mode === "hybrid") target.append(node("p", "Dense와 BM25의 원점수는 척도가 다릅니다. RRF는 각 검색의 순위를 사용해 결합하며, 점수는 정답 확률이 아닙니다.", "note"));
  for (const [index, candidate] of candidates.entries()) {
    const row = candidate.evidence, id = candidate.chunkId;
    const section = card(`${index + 1}. ${text(row.title, "제목 없음")}`);
    if (candidate.selected) section.classList.add("selected-evidence");
    const badges = node("div", "", "evidence-badges");
    badges.append(badge(row.doc_type === "background" ? "배경 지식" : "전시품 설명"), badge(candidate.selected ? "생성 근거" : "검색 후보", candidate.selected ? "ready" : undefined));
    for (const column of columns) if (candidate[column]) badges.append(badge(`${column === "rrf" ? "RRF" : RETRIEVAL_LABELS[column]} ${rankText(candidate[column])}`));
    section.append(badges, node("p", text(row.text, "")), node("p", `${text(row.source)} · ${text(row.parent_doc_id)}`, "note"), node("p", id, "evidence-id"));
    const link = safeLink(row.source_url);
    if (link) section.append(link);
    section.append(details("근거 필드 보기", row));
    target.append(section);
  }
}
function renderPrompts(target: HTMLElement, run: LabRun): void {
  if (identificationNotice(run)) {
    addEmpty(target, "작품 식별 안내로 종료되어 답변 생성 프롬프트가 없습니다.");
    return;
  }
  const prompts = run.events.filter(event => event.type === "prompt");
  if (!prompts.length) {
    addEmpty(target, isPrecomputedIntro(run)
      ? "사전 해설을 사용하여 이번 실행에는 모델 호출과 생성 프롬프트가 없습니다."
      : "실제 모델 호출의 프롬프트가 아직 없습니다.");
    return;
  }
  for (const event of prompts) {
    const section = card(event.data.purpose === "rewrite" ? "질의 재작성 요청" : "답변 생성 요청");
    section.append(node("p", "실제 모델에 전달한 instructions와 input_text입니다. 화면에서 다시 구성한 값이 아닙니다.", "note"));
    section.append(node("h4", "instructions"), node("pre", text(event.data.instructions, "")), node("h4", "input_text"), node("pre", text(event.data.input_text, "")));
    target.append(section);
  }
}
function renderHistory(target: HTMLElement, run: LabRun): void {
  const start = latest(run, "run_started");
  if (!start) { addEmpty(target, "입력 문맥을 기다리고 있습니다."); return; }
  target.append(node("p", "이번 호출에 실제 전달한 이전 대화입니다. 현재 질문은 별도로 전달하며, history는 검증된 KB 근거가 아닙니다.", "note"));
  const history = list(start.data.history);
  if (!history.length) addEmpty(target, "이 실행은 이전 대화 없이 시작했습니다.");
  for (const message of history) {
    const section = card(message.role === "assistant" ? "Assistant" : "User");
    section.append(node("p", text(message.text, "")));
    target.append(section);
  }
  target.append(details("원래 입력 문맥", start.data));
}
function renderInspector(): void {
  const target = element("inspect-content"), run = log.find(selectedRunId);
  target.replaceChildren();
  const state = element("run-state");
  state.textContent = run ? statusLabel(run) : "실행 전";
  state.dataset.state = run?.status ?? "";
  element("inspect-context").textContent = run ? `${run.unconfirmed_artwork ? "작품 미확정" : run.artwork.title} · ${run.kind === "intro" ? "자동 해설" : "질의응답"} · ${runConfigurationLabel(run)} · ${run.run_id.slice(0, 8)}` : "대화에서 확인할 턴을 선택하세요.";
  renderTiming();
  if (!run) { addEmpty(target, "실행 결과가 여기에 표시됩니다."); return; }
  if (selectedTab === "process") renderProcess(target, run);
  else if (selectedTab === "evidence") renderEvidence(target, run);
  else if (selectedTab === "prompt") renderPrompts(target, run);
  else if (selectedTab === "history") renderHistory(target, run);
  else target.append(jsonBlock(run));
}

function renderTiming(): void {
  const run = log.find(selectedRunId);
  for (const [index, name] of (["routing", "rewriting", "retrieval", "generation"] as const).entries()) {
    const timing = run ? runClock.stage(run, name) : { status: "waiting" as const };
    const target = element(`${name}-time`);
    if (name === "rewriting" || name === "generation") {
      const reported = run && latest(run, name === "rewriting" ? "rewrite_response" : "generation_response")?.data.service_tier;
      target.textContent = formatStageTiming(timing, "milliseconds") + (typeof reported === "string" ? ` · 실제 ${reported}` : "");
    } else {
      target.textContent = formatStageTiming(timing);
    }
    target.dataset.state = timing.status;
    (element("stages").children[index] as HTMLElement).dataset.state = timing.status === "completed" ? "done"
      : timing.status === "unavailable" || timing.status === "not_run" ? "skipped" : timing.status;
  }
  for (const name of ["embedding", "dense_search", "bm25_tokenization", "bm25_search", "fusion", "reranking"] as const) {
    const timing = run ? runClock.stage(run, name) : { status: "waiting" as const };
    const target = element(`${name}-time`);
    target.textContent = formatStageTiming(timing, "milliseconds");
    target.dataset.state = timing.status;
  }
  const processing = run ? runClock.embeddingProcessing(run) : { status: "waiting" as const };
  const processingTarget = element("openai-processing-time");
  processingTarget.textContent = processing.durationMs === undefined
    ? formatStageTiming(processing, "milliseconds") : `${processing.durationMs.toFixed(1)} ms`;
  processingTarget.dataset.state = processing.status;
  const terminal = run?.events.find(event => ["run_finished", "run_error", "run_cancelled"].includes(event.type));
  const firstText = run?.events.find(event => event.type === "text_delta");
  const firstMs = terminal?.data.first_text_ms ?? firstText?.elapsed_ms;
  const total = run ? `${terminal ? "" : "약 "}${(runClock.elapsed(run) / 1000).toFixed(1)}초` : "—";
  element("total-time").textContent = `전체 경과 ${total} · 첫 답변까지 ${typeof firstMs === "number" ? `${(firstMs / 1000).toFixed(1)}초` : "—"}`;
  const usage = run && latest(run, "generation_response")?.data;
  const ttft = run && latest(run, "generation_first_text")?.data.duration_ms;
  const cache = element("cache-usage");
  cache.hidden = !usage && typeof ttft !== "number";
  cache.textContent = `생성 API 첫 텍스트 ${typeof ttft === "number" ? ttft + " ms" : "—"} · 입력 ${usage?.input_tokens ?? "—"} · 캐시 읽기 ${usage?.cached_tokens ?? "—"} · 캐시 쓰기 ${usage?.cache_write_tokens ?? "—"} 토큰`;
  const ticking = run?.status === "running" && !terminal && !disposed;
  if (ticking && timingTimer === null) timingTimer = setInterval(renderTiming, 100);
  else if (!ticking && timingTimer !== null) { clearInterval(timingTimer); timingTimer = null; }
}

function renderDocuments(data: Documents): void {
  const target = element("documents");
  target.replaceChildren();
  element("document-count").textContent = `${data.documents.length}개 문서 · ${data.total_chunks}개 청크`;
  if (!data.documents.length) { addEmpty(target, "이 작품에 연결된 자료가 없습니다."); return; }
  for (const group of data.documents) {
    const outer = node("details", "", "document-group");
    const summary = node("summary", group.title);
    summary.append(node("small", `${group.doc_type === "background" ? "배경 지식" : "전시품 설명"} · ${group.chunks.length}개 청크 · ${group.source}`));
    outer.append(summary, node("p", group.parent_doc_id, "evidence-id"));
    const link = safeLink(group.source_url);
    if (link) outer.append(link);
    const container = node("div", "", "document-chunks");
    for (const chunk of group.chunks) {
      const section = card(`청크 ${typeof chunk.chunk_index === "number" ? chunk.chunk_index + 1 : ""}`);
      section.append(node("p", text(chunk.text, "")), node("p", text(chunk.chunk_id), "evidence-id"), details("원본 payload 보기", chunk));
      if (typeof chunk.bm25_source_text === "string") section.append(details("BM25 검색 원문", chunk.bm25_source_text));
      if (typeof chunk.bm25_text === "string") section.append(details("BM25 토큰화 결과", chunk.bm25_text));
      const bm25 = chunk.bm25;
      if (bm25) section.append(details("BM25 색인 메타데이터", bm25));
      container.append(section);
    }
    outer.append(container);
    target.append(outer);
  }
}
function renderScenarioQuestions(): void {
  const target = element("scenario-questions");
  target.replaceChildren();
  for (const question of currentExhibit()?.questions ?? []) {
    const button = node("button", `${question.kind === "supported" ? "근거 있음" : "근거 부족"} · ${question.text}`, "quiet");
    button.type = "button";
    button.onclick = () => { questionInput.value = question.text; questionInput.focus(); updateControls(); };
    target.append(button);
  }
}
async function refreshStatus(): Promise<void> {
  const button = element<HTMLButtonElement>("refresh-status"), pill = element("connection-badge");
  button.disabled = true;
  try {
    status = await requestJson<LabStatus>("/status");
    if (disposed) return;
    const defaultScope = status.settings.search_scope;
    if (!scopeInitialized && !scopeTouched && (defaultScope === "room" || defaultScope === "corpus")) {
      scopeInput.value = defaultScope;
      scopeInitialized = true;
    }
    renderModeStatus();
    const readiness = modeReadiness(status, selectedMode());
    if (readiness.error) notice(readiness.error, true);
    else if (!active && !preparing) notice("작품을 선택해 해설을 생성하거나 질문을 실행하세요.");
    if (!session && currentExhibit() && !preparing) await replaceSession();
  } catch (error) {
    status = null;
    pill.textContent = "Core 연결 실패";
    pill.dataset.state = "error";
    notice(error instanceof Error ? error.message : "실험실 상태를 확인하지 못했습니다.", true);
  } finally { button.disabled = false; updateControls(); }
}
function releaseSession(id: string, keepalive = false): void {
  void fetch(`${LAB_API}/sessions/${encodeURIComponent(id)}`, { method: "DELETE", keepalive }).catch(() => undefined);
}
function cancelRun(message = "사용자가 실행을 중단했습니다."): void {
  const previous = active;
  if (!previous) return;
  active = null;
  closingRuns++;
  // 서버 취소 요청과 fetch 중단을 모두 연결합니다. 답변 재요청은 하지 않습니다.
  const cancellation = requestJson(`/sessions/${encodeURIComponent(previous.sessionId)}/cancel`, {
    method: "POST", body: JSON.stringify({ run_id: previous.id }), keepalive: true, signal: AbortSignal.timeout(5000),
  });
  void Promise.allSettled([cancellation, previous.settled]).then(() => { closingRuns--; scheduleRender(); });
  previous.controller.abort();
  const run = log.find(previous.id);
  if (run) runClock.stop(run);
  log.markEnded(previous.id, "cancelled", message, run ? runClock.elapsed(run) : undefined);
  scheduleRender();
}
async function replaceSession(): Promise<void> {
  const artwork = currentExhibit();
  if (!artwork) return;
  const epoch = ++selectionEpoch;
  selectionController?.abort();
  const controller = new AbortController();
  selectionController = controller;
  cancelRun("작품 변경 또는 새 대화로 실행을 중단했습니다.");
  if (session) releaseSession(session.session_id);
  session = null;
  preparing = true;
  questionInput.value = "";
  element("session-label").textContent = "새 대화 준비 중";
  element("document-count").textContent = "조회 중";
  element("documents").replaceChildren(node("p", "연결 자료를 불러오고 있습니다.", "empty-copy"));
  renderScenarioQuestions();
  updateControls();
  notice(`${artwork.title}의 실험 세션을 준비하고 있습니다.`);
  let created: Session | null = null;
  try {
    created = await requestJson<Session>("/sessions", { method: "POST", body: JSON.stringify({ artwork_id: artwork.id }), signal: controller.signal });
    if (epoch !== selectionEpoch || disposed) { releaseSession(created.session_id); return; }
    session = created;
    element("session-label").textContent = `세션 ${created.session_id.slice(0, 8)} · 최근 ${created.history_limit}개 메시지`;
    const documents = await requestJson<Documents>(`/exhibits/${encodeURIComponent(artwork.id)}/documents`, { signal: controller.signal });
    if (epoch !== selectionEpoch || disposed) return;
    renderDocuments(documents);
    const readiness = modeReadiness(status, selectedMode());
    notice(readiness.error ?? "새 대화를 시작했습니다. 이전 실행 상세는 다운로드할 수 있도록 브라우저에 남아 있습니다.", !readiness.ready);
  } catch (error) {
    if (epoch !== selectionEpoch || disposed) { if (created) releaseSession(created.session_id); return; }
    if (error instanceof DOMException && error.name === "AbortError") return;
    element("document-count").textContent = "조회 실패";
    element("documents").replaceChildren(node("p", "자료를 불러오지 못했습니다. 연결 상태를 확인한 뒤 새 대화를 눌러 다시 시도하세요.", "empty-copy"));
    element("session-label").textContent = session ? `세션 ${session.session_id.slice(0, 8)}` : "세션 생성 실패";
    notice(error instanceof Error ? error.message : "실험 세션을 준비하지 못했습니다.", true);
  } finally {
    if (epoch === selectionEpoch) { preparing = false; updateControls(); }
  }
}
async function execute(kind: "intro" | "question"): Promise<void> {
  if (!session || !status || !modeReadiness(status, selectedMode()).ready || active || closingRuns || preparing || prewarming || disposed) return;
  if (!finalKInput.reportValidity()) return;
  const final_k = finalKInput.disabled || finalKInput.value === "" ? undefined : finalKInput.valueAsNumber;
  const question = kind === "intro" ? "이 전시품을 짧게 소개해 주세요." : questionInput.value.trim();
  if (!question || question.length > 2000) return;
  const preset = kind === "intro" ? "baseline" : presetInput.value as LabRun["preset"];
  if (preset === "conditional" && !status.configured.decision) { notice("조건부 실행에는 서버의 Jev 설정이 필요합니다. 기준 방식을 선택할 수 있습니다.", true); return; }
  let finish!: () => void;
  const settled = new Promise<void>(resolve => { finish = resolve; });
  const current: ActiveRun = { id: crypto.randomUUID(), sessionId: session.session_id, controller: new AbortController(), settled, finish };
  active = current;
  const retrieval_mode = selectedMode();
  const search_scope = selectedScope();
  const rerank_enabled = rerankInput.value === "on";
  const pin_artwork_description = pinInput.value === "on";
  const include_display_summary = displaySummaryInput.value === "on";
  const unconfirmed_artwork = kind === "question" && questionArtwork.value === "unconfirmed";
  const prompt_mode = promptInput.value as PromptMode;
  const tiers = {
    rewrite_service_tier: preset === "baseline" ? undefined : selectedTier(rewriteTierInput),
    generation_service_tier: selectedTier(generationTierInput),
  };
  const run = createRun({ run_id: current.id, session_id: session.session_id, artwork: session.artwork, kind, preset, question, retrieval_mode, search_scope, rerank_enabled, pin_artwork_description, include_display_summary, unconfirmed_artwork, prompt_mode, final_k, ...tiers });
  log.add(run);
  runClock.start(run);
  selectedRunId = current.id;
  notice(kind === "intro" ? "저장된 자동 해설을 조회합니다. 없으면 선택한 검색 방식으로 생성합니다." : "질문과 이전 대화를 사용해 실행합니다.");
  if (kind === "question") questionInput.value = "";
  scheduleRender();
  updateControls();
  try {
    await streamRun(current.sessionId, { run_id: current.id, kind, question: kind === "intro" ? "" : question, preset, retrieval_mode, search_scope, prompt_mode, final_k, ...tiers,
      ...(pin_artwork_description ? { pin_artwork_description } : {}),
      ...(include_display_summary ? { include_display_summary } : {}),
      ...(unconfirmed_artwork ? { unconfirmed_artwork } : {}),
      ...(rerank_enabled ? { rerank_enabled } : {}) }, event => {
      if (active !== current || event.run_id !== current.id || disposed) return;
      const accepted = log.accept(event);
      const recorded = log.find(current.id);
      if (accepted && recorded) runClock.accept(recorded, event);
      if (!accepted) {
        cancelRun("브라우저 기록 용량 상한에 도달해 실행을 중단했습니다.");
        notice("한 실행의 기록이 5 MiB 상한에 도달했습니다. 보관된 부분 기록을 다운로드할 수 있습니다.", true);
      }
      scheduleRender();
    }, current.controller.signal);
    if (active === current) {
      log.confirmStreamEnd(current.id);
      const finished = log.find(current.id);
      if (finished?.status === "completed" && identificationNotice(finished)) {
        notice("ArtworkIdentificationRequired 수신 · 작품 식별 안내로 종료했습니다.");
      } else if (finished?.status === "completed") notice(isPrecomputedIntro(finished)
        ? "사전 해설을 불러왔습니다. 실행 과정에서 문안 버전을, 검색 근거 탭에서 작성 당시 출처를 확인하세요."
        : "실행이 완료됐습니다. 검색 근거와 실제 프롬프트를 확인하세요.");
      else if (finished?.status === "error") notice(text(latest(finished, "run_error")?.data.message, "실행 중 오류가 발생했습니다."), true);
      else notice("실행이 중단됐습니다.");
    }
  } catch (error) {
    if (active !== current || disposed) return;
    const message = error instanceof Error ? error.message : "실행 요청을 처리하지 못했습니다.";
    const failed = log.find(current.id);
    if (failed) runClock.stop(failed);
    log.markEnded(current.id, current.controller.signal.aborted ? "cancelled" : "error", message,
      failed ? runClock.elapsed(failed) : undefined);
    notice(message, true);
  } finally {
    if (active === current) active = null;
    current.finish();
    scheduleRender();
  }
}
function download(runs: readonly LabRun[]): void {
  if (!runs.length) return;
  const blob = new Blob([exportRuns(runs)], { type: "application/x-ndjson;charset=utf-8" });
  const url = URL.createObjectURL(blob), anchor = node("a");
  anchor.href = url;
  anchor.download = `rag-lab-${new Date().toISOString().replace(/[:.]/g, "-")}.jsonl`;
  document.body.append(anchor);
  anchor.click();
  anchor.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}
function cleanup(): void {
  if (disposed) return;
  cancelRun("페이지를 종료해 실행을 중단했습니다.");
  disposed = true;
  if (timingTimer !== null) { clearInterval(timingTimer); timingTimer = null; }
  selectionEpoch++;
  selectionController?.abort();
  if (session) releaseSession(session.session_id, true);
  session = null;
}

element<HTMLFormElement>("question-form").onsubmit = event => { event.preventDefault(); void execute("question"); };
questionInput.oninput = updateControls;
presetInput.onchange = updateControls;
rerankInput.onchange = updateControls;
pinInput.onchange = updateControls;
modeInput.onchange = () => {
  renderModeStatus(); updateControls();
  const readiness = modeReadiness(status, selectedMode());
  notice(readiness.error ?? `${RETRIEVAL_LABELS[selectedMode()]} 검색으로 다음 실행을 진행합니다. 대화 이력은 유지됩니다.`, !readiness.ready);
};
scopeInput.onchange = () => {
  scopeTouched = true;
  renderModeStatus(); updateControls();
  notice(`${SEARCH_SCOPE_LABELS[selectedScope()]} 범위로 다음 검색을 진행합니다. 대화 이력은 유지됩니다.`);
};
artworkInput.onchange = () => void replaceSession();
newSessionButton.onclick = () => void replaceSession();
introButton.onclick = () => void execute("intro");
prewarmButton.onclick = async () => {
  if (prewarmButton.disabled) return;
  prewarming = true;
  updateControls();
  notice("선택한 생성 프롬프트를 예열하고 있습니다.");
  try {
    const result = await requestJson<{ cached_tokens?: number; cache_write_tokens?: number }>("/prewarm", {
      method: "POST", body: JSON.stringify({ prompt_mode: promptInput.value, generation_service_tier: selectedTier(generationTierInput) }),
    });
    notice(`예열 요청 완료 · 캐시 읽기 ${result.cached_tokens ?? "—"} · 쓰기 ${result.cache_write_tokens ?? "—"} 토큰`);
  } catch (error) {
    notice(error instanceof Error ? error.message : "프롬프트 예열 실패", true);
  } finally {
    prewarming = false;
    updateControls();
  }
};
cancelButton.onclick = () => { cancelRun(); notice("실행을 중단했습니다. 서버 이벤트와 부분 답변은 선택한 실행 기록에서 확인할 수 있습니다."); };
element<HTMLButtonElement>("refresh-status").onclick = () => void refreshStatus();
element<HTMLButtonElement>("download-selected").onclick = () => { const run = log.find(selectedRunId); if (run) download([run]); };
element<HTMLButtonElement>("download-all").onclick = () => download(log.runs);
const tabs = [...document.querySelectorAll<HTMLButtonElement>("[data-tab]")];
function activateTab(button: HTMLButtonElement): void {
  selectedTab = button.dataset.tab!;
  for (const tab of tabs) { tab.setAttribute("aria-selected", String(tab === button)); tab.tabIndex = tab === button ? 0 : -1; }
  element("inspect-content").setAttribute("aria-labelledby", button.id);
  renderInspector();
}
for (const tab of tabs) {
  tab.onclick = () => activateTab(tab);
  tab.onkeydown = event => {
    if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
    event.preventDefault();
    const index = event.key === "Home" ? 0 : event.key === "End" ? tabs.length - 1
      : (tabs.indexOf(tab) + (event.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length;
    activateTab(tabs[index]); tabs[index].focus();
  };
}
window.addEventListener("pagehide", cleanup, { once: true });
if (import.meta.hot) import.meta.hot.dispose(cleanup);

async function initialize(): Promise<void> {
  const statusTask = refreshStatus();
  try {
    const data = await requestJson<{ exhibits: Exhibit[] }>("/exhibits");
    if (disposed) return;
    exhibits = data.exhibits;
    element("artwork-label").textContent = `전시품 · 시나리오 ${exhibits.length}개`;
    artworkInput.replaceChildren();
    for (const exhibit of exhibits) {
      const option = node("option", `${exhibit.scenario_id} · ${exhibit.title}`);
      option.value = exhibit.id;
      artworkInput.append(option);
    }
    artworkInput.disabled = exhibits.length === 0;
    if (exhibits.length && !preparing && !session) await replaceSession();
    else if (!exhibits.length) notice("실험할 작품 목록이 없습니다.", true);
  } catch (error) {
    artworkInput.replaceChildren(node("option", "작품 목록을 불러오지 못했습니다."));
    notice(error instanceof Error ? error.message : "작품 목록 조회 실패", true);
  }
  await statusTask;
}
void initialize();
