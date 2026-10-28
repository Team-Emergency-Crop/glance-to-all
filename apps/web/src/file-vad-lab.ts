import { analyzeVadSamples, decodeVadFile } from "./vad/file-vad.ts";
import { MAX_UTTERANCE_MS, VAD_FRAME_SAMPLES, VAD_MODEL, VAD_SAMPLE_RATE, VAD_TUNING } from "./vad/settings.ts";
import { encodeMonoWav, float32ToPcm16 } from "./vad/wav.ts";

export function setupFileVadLab(beforeAudio: () => void) {
  const root = document.getElementById("file-vad-lab")!;
  const get = <T extends HTMLElement>(id: string) => document.getElementById(id) as T;
  const input = get<HTMLInputElement>("file-vad-input");
  const start = get<HTMLButtonElement>("file-vad-start");
  const cancel = get<HTMLButtonElement>("file-vad-cancel");
  const original = get<HTMLAudioElement>("file-vad-original");
  const progress = get<HTMLProgressElement>("file-vad-progress");
  const status = get("file-vad-status");
  const list = get<HTMLOListElement>("file-vad-segments");
  const events = get<HTMLOListElement>("file-vad-events");
  const download = get<HTMLAnchorElement>("file-vad-download");
  const listeners = new AbortController();
  const options = { signal: listeners.signal };
  let controller: AbortController | null = null;
  let file: File | null = null;
  let originalUrl: string | null = null;
  let playGeneration = 0;
  const resultUrls: string[] = [];
  const url = (blob: Blob) => {
    const value = URL.createObjectURL(blob);
    resultUrls.push(value);
    return value;
  };
  const pause = () => {
    playGeneration++;
    root.querySelectorAll("audio").forEach(audio => audio.pause());
  };
  const clearResults = () => {
    list.replaceChildren();
    events.replaceChildren();
    download.hidden = true;
    download.removeAttribute("href");
    resultUrls.splice(0).forEach(value => URL.revokeObjectURL(value));
    progress.value = 0;
  };
  const play = (audio: HTMLAudioElement) => {
    const request = playGeneration;
    void audio.play().catch(() => {
      if (request === playGeneration && !listeners.signal.aborted && root.contains(audio)) {
        status.textContent = "재생하지 못했습니다. 오디오의 재생 버튼을 눌러 다시 확인하세요.";
      }
    });
  };
  root.addEventListener("play", event => {
    const audio = event.target as HTMLAudioElement;
    if (document.visibilityState !== "visible") { audio.pause(); return; }
    beforeAudio();
    root.querySelectorAll("audio").forEach(other => { if (other !== audio) other.pause(); });
  }, { ...options, capture: true });
  input.addEventListener("change", () => {
    if (controller) return;
    const selected = input.files?.[0];
    input.value = "";
    if (!selected) return;
    pause();
    clearResults();
    if (originalUrl) URL.revokeObjectURL(originalUrl);
    file = selected;
    originalUrl = URL.createObjectURL(file);
    original.src = originalUrl;
    original.hidden = false;
    get("file-vad-name").textContent = file.name;
    start.disabled = false;
    status.textContent = "원본을 듣고 파일 VAD 분석을 누르세요.";
  }, options);
  root.addEventListener("click", event => {
    const button = (event.target as HTMLElement).closest<HTMLButtonElement>("button[data-start-ms]");
    if (!button) return;
    original.currentTime = Number(button.dataset.startMs) / 1000;
    play(original);
  }, options);
  cancel.addEventListener("click", () => controller?.abort(), options);
  start.addEventListener("click", () => {
    if (!file || controller || document.visibilityState !== "visible") return;
    const selected = file;
    const run = new AbortController();
    controller = run;
    beforeAudio();
    pause();
    clearResults();
    input.disabled = start.disabled = true;
    cancel.disabled = false;
    status.textContent = "파일 디코딩·모델 준비 중…";
    void (async () => {
      try {
        const { audio, sha256 } = await decodeVadFile(selected);
        run.signal.throwIfAborted();
        const result = await analyzeVadSamples(audio, run.signal, fraction => {
          if (run.signal.aborted) return;
          progress.value = fraction;
          status.textContent = `분석 중 · ${(fraction * 100).toFixed(0)}%`;
        });
        run.signal.throwIfAborted();
        const stem = selected.name.replace(/\.[^.]+$/, "");
        const eventLabels = { speech_start: "시작 감지", misfire: "짧은 감지 폐기", max_duration: "15초 상한 · 발화 폐기" };
        result.events.forEach(event => {
          const entry = document.createElement("li");
          entry.append(`${(event.atMs / 1000).toFixed(3)}초 · ${eventLabels[event.type]}${event.endReason === "file_end" ? " · 파일 끝에서 강제 폐기" : ""} `);
          const seek = document.createElement("button");
          seek.type = "button";
          seek.dataset.startMs = String(Math.max(0, event.atMs - 1000));
          seek.textContent = "원본에서 1초 전부터 듣기";
          entry.append(seek);
          events.append(entry);
        });
        result.segments.forEach((segment, index) => {
          const entry = document.createElement("li");
          const label = document.createElement("p");
          const seconds = (ms: number) => (ms / 1000).toFixed(3);
          label.textContent = `${seconds(segment.startMs)}–${seconds(segment.endMs)}초 · ${seconds(segment.endMs - segment.startMs)}초 · ${segment.endReason === "silence" ? "정상 완료" : "파일 끝 · 미완료(실시간 중단 시 폐기)"}`;
          const clip = document.createElement("audio");
          clip.controls = true;
          clip.preload = "none";
          clip.setAttribute("aria-label", `검출 구간 ${index + 1} 다시 듣기`);
          clip.src = url(new Blob([encodeMonoWav(float32ToPcm16(segment.audio), VAD_SAMPLE_RATE)], { type: "audio/wav" }));
          const seek = document.createElement("button");
          seek.type = "button";
          seek.textContent = "원본에서 이 위치 듣기";
          seek.dataset.startMs = String(segment.startMs);
          const save = document.createElement("a");
          save.className = "recording-download";
          save.href = clip.src;
          save.download = `${stem}-vad-${String(index + 1).padStart(3, "0")}.wav`;
          save.textContent = "구간 WAV 저장";
          entry.append(label, clip, seek, save);
          list.append(entry);
        });
        const report = {
          fileName: selected.name, sha256, durationMs: audio.length * 1000 / VAD_SAMPLE_RATE,
          sampleRateHz: VAD_SAMPLE_RATE, frameSamples: VAD_FRAME_SAMPLES,
          analysisMode: "file", model: VAD_MODEL, vadWebVersion: "0.0.31", settings: VAD_TUNING,
          maxUtteranceMs: MAX_UTTERANCE_MS, speechStarts: result.speechStarts, misfires: result.misfires,
          analyzedUntilMs: result.analyzedUntilMs, stoppedByLimit: result.stoppedByLimit,
          events: result.events,
          segments: result.segments.map(({ audio: _audio, ...timing }) => timing),
        };
        download.href = url(new Blob([JSON.stringify(report, null, 2)], { type: "application/json" }));
        download.download = `${stem}-vad.json`;
        download.hidden = false;
        const completed = result.segments.filter(segment => segment.endReason === "silence").length;
        status.textContent = `${result.stoppedByLimit ? `15초 상한으로 ${(result.analyzedUntilMs / 1000).toFixed(3)}초에서 중단 · 이후 미분석` : "분석 완료"} · 정상 ${completed}개 · 미완료 ${result.segments.length - completed}개 · 시작 감지 ${result.speechStarts}회 · 짧은 감지 폐기 ${result.misfires}회`;
      } catch (error) {
        if (!listeners.signal.aborted) status.textContent = run.signal.aborted ? "분석을 중단했습니다. 다시 시작할 수 있습니다." : error instanceof Error ? error.message : "파일 분석에 실패했습니다.";
      } finally {
        controller = null;
        if (!listeners.signal.aborted) {
          input.disabled = start.disabled = false;
          cancel.disabled = true;
        }
      }
    })();
  }, options);
  return {
    pause() { controller?.abort(); pause(); },
    dispose() {
      listeners.abort();
      controller?.abort();
      pause();
      clearResults();
      if (originalUrl) URL.revokeObjectURL(originalUrl);
      original.removeAttribute("src");
      original.load();
    },
  };
}
