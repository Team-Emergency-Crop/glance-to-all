import { encodeMonoWav, float32ToPcm16 } from "../vad/wav.ts";
import type { AudioReceiver, AudioTurnRef, ReceivedPhrase } from "./receiver.ts";

export type MockScenario = "normal" | "cancel" | "replace" | "context" | "duplicate";
export interface MockClip { label: string; audio: Blob }

/** 원본 음성·외부 API 없이 기본 수신 실험에 사용할 짧은 확인음 WAV를 만든다. */
export function createMockClips(): MockClip[] {
  return [330, 440, 550].map((frequency, index) => {
    const rate = 16000;
    const samples = new Float32Array(rate * (index === 0 ? 1.2 : 0.8));
    for (let sample = 0; sample < samples.length; sample++) {
      const fade = Math.min(1, sample / 160, (samples.length - 1 - sample) / 160);
      samples[sample] = 0.08 * fade * Math.sin(2 * Math.PI * frequency * sample / rate);
    }
    return {
      label: `확인음 ${index + 1}`,
      audio: new Blob([encodeMonoWav(float32ToPcm16(samples), rate)], { type: "audio/wav" }),
    };
  });
}

function wait(milliseconds: number, signal: AbortSignal): Promise<void> {
  signal.throwIfAborted();
  return new Promise((resolve, reject) => {
    const finish = () => { signal.removeEventListener("abort", abort); resolve(); };
    const timer = setTimeout(finish, milliseconds);
    const abort = () => { clearTimeout(timer); reject(signal.reason); };
    signal.addEventListener("abort", abort, { once: true });
  });
}

/**
 * 첫 WAV와 play 호출은 첫 await 전에 실행해 시작 버튼의 사용자 동작을 이용한다.
 */
export async function runMockScenario(
  receiver: AudioReceiver,
  scenario: MockScenario,
  clips: readonly MockClip[],
  signal: AbortSignal,
  report: (message: string) => void,
): Promise<void> {
  signal.throwIfAborted();
  if (!clips.length) throw new Error("모의 수신에 사용할 음성이 필요합니다.");
  const sessionId = `mock-${crypto.randomUUID()}`;
  const turn = (turnId: string, version = 1): AudioTurnRef => ({ sessionId, turnId, artworkContextVersion: version });
  const first = turn("mock-turn-1");
  const send = (ref: AudioTurnRef, index: number, clipIndex = index) => {
    signal.throwIfAborted();
    const clip = clips[clipIndex % clips.length];
    const phrase: ReceivedPhrase = { ref, index, ...clip };
    const result = receiver.receive(phrase);
    report(`${ref.turnId} · 구절 ${index} ${result.accepted ? "수신" : `폐기 · ${result.reason}`}`);
  };
  const canContinueFrom = (ref: AudioTurnRef): boolean => {
    const snapshot = receiver.snapshot;
    const current = snapshot.ref;
    if (snapshot.state === "receiving" && current?.sessionId === ref.sessionId
      && current.turnId === ref.turnId && current.artworkContextVersion === ref.artworkContextVersion) return true;
    // 늦은 WAV는 전달하되, 중단된 실험의 예약된 제어가 새 턴을 열지는 않는다.
    send(ref, 1);
    report("중단되거나 교체된 모의 실행의 예약된 턴·문맥 전환을 건너뜁니다.");
    return false;
  };
  receiver.connect(sessionId);
  receiver.activate(first);
  send(first, 0);
  receiver.play();

  if (scenario === "normal") {
    for (let index = 1; index < clips.length; index++) {
      await wait(350, signal);
      send(first, index);
    }
    receiver.finish(first, clips.length);
  } else if (scenario === "cancel") {
    await wait(350, signal);
    receiver.cancel(first);
    report("Core의 대상 턴 취소를 모의 적용했습니다.");
    await wait(250, signal);
    send(first, 1);
    receiver.finish(first, 2);
  } else if (scenario === "replace") {
    await wait(350, signal);
    if (!canContinueFrom(first)) return;
    const second = turn("mock-turn-2");
    receiver.activate(second);
    send(second, 0, 1);
    receiver.play();
    await wait(200, signal);
    report(`이전 턴의 늦은 취소: ${receiver.cancel(first) ? "적용" : "무시"}`);
    send(first, 1);
    send(second, 1, 2);
    receiver.finish(second, 2);
  } else if (scenario === "context") {
    await wait(350, signal);
    if (!canContinueFrom(first)) return;
    receiver.setContext(2);
    const second = turn("mock-turn-2", 2);
    receiver.activate(second);
    send(second, 0, 1);
    receiver.play();
    await wait(350, signal);
    if (!canContinueFrom(second)) return;
    receiver.setContext(3);
    const third = turn("mock-turn-3", 3);
    receiver.activate(third);
    send(third, 0, 0);
    receiver.play();
    send(first, 1);
    report("A→B→A의 문맥 버전 1→2→3을 모의 적용했습니다.");
    receiver.finish(third, 1);
  } else if (scenario === "duplicate") {
    send(first, 0);
    send(first, 2);
    await wait(350, signal);
    send(first, 1);
    receiver.finish(first, 2);
  } else {
    throw new Error("지원하지 않는 모의 수신 시나리오입니다.");
  }
  report("모의 입력 전송을 마쳤습니다. 실제 재생 완료는 수신 상태에서 확인하세요.");
}
